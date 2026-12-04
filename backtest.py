#!/usr/bin/env python3
"""XT BTCUSDT 1-minute London/New York session strategy backtester.

Downloads public XT Futures candles, validates the data, runs independent
strategy/RR experiments, and writes auditable CSV/JSON/Markdown outputs.
No API key is required. Funding is not modelled.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from zoneinfo import ZoneInfo

BASE_URL = "https://fapi.xt.com/future/market/v1/public/q/kline"
SYMBOL = os.getenv("SYMBOL", "btc_usdt").strip().lower()
INTERVAL = "1m"
API_LIMIT = 1500
INITIAL_EQUITY = float(os.getenv("INITIAL_EQUITY", "200"))
RISK_PCT = float(os.getenv("RISK_PCT", "0.025"))
LEVERAGE = float(os.getenv("LEVERAGE", "10"))
TAKER_FEE = float(os.getenv("TAKER_FEE", "0.0005"))
SLIPPAGE = float(os.getenv("SLIPPAGE", "0.0001"))
STOP_BUFFER = float(os.getenv("STOP_BUFFER", "0.01"))
WINDOW_MINUTES = int(os.getenv("WINDOW_MINUTES", "90"))
MIN_COVERAGE = float(os.getenv("MIN_COVERAGE", "98"))
START_DATE = os.getenv("START_DATE", "2026-10-03")
END_DATE = os.getenv("END_DATE", "2026-12-03")  # exclusive
OUT = Path(os.getenv("OUTPUT_DIR", "output"))
OUT.mkdir(parents=True, exist_ok=True)

UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")
NEW_YORK = ZoneInfo("America/New_York")
LOG = logging.getLogger("xt_backtest")


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (compatible; XT-BTC-Backtester/3.0)",
        "Accept": "application/json",
    })
    retry = Retry(
        total=5, connect=5, read=5, status=5,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def utc_ms(ts: pd.Timestamp) -> int:
    return int(ts.timestamp() * 1000)


def parse_timestamp(value: Any) -> pd.Timestamp:
    number = int(float(value))
    if abs(number) < 10_000_000_000:
        number *= 1000
    return pd.to_datetime(number, unit="ms", utc=True)


def fetch_klines(start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Fetch [start,end) in bounded pages; never silently fabricate missing data."""
    session = make_session()
    all_rows: list[dict[str, Any]] = []
    cursor = start
    minute = pd.Timedelta(minutes=1)
    page_number = 0

    while cursor < end:
        page_number += 1
        # XT documents a maximum limit of 1500. A page spans at most 1500 minutes.
        page_end = min(cursor + minute * (API_LIMIT - 1), end - minute)
        params = {
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "startTime": utc_ms(cursor),
            "endTime": utc_ms(page_end),
            "limit": API_LIMIT,
        }
        try:
            response = session.get(BASE_URL, params=params, timeout=(15, 45))
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise RuntimeError(
                f"XT request failed on page {page_number}, from {cursor}: {exc}"
            ) from exc
        except ValueError as exc:
            body = getattr(response, "text", "")[:500]
            raise RuntimeError(f"XT returned non-JSON data: {body}") from exc

        if not isinstance(payload, dict):
            raise RuntimeError(f"Unexpected XT response type: {type(payload).__name__}")
        code = payload.get("returnCode")
        if code not in (0, "0", None):
            detail = payload.get("error") or payload.get("msgInfo") or payload
            raise RuntimeError(f"XT API rejected request (returnCode={code}): {detail}")

        rows = payload.get("result")
        if not isinstance(rows, list):
            detail = payload.get("error") or payload.get("msgInfo") or str(payload)[:500]
            raise RuntimeError(f"XT response has no result list: {detail}")
        if not rows:
            # Empty page: skip to the next requested page boundary.
            cursor = page_end + minute
            LOG.warning("XT returned an empty page at %s", cursor)
            continue

        all_rows.extend(rows)
        page_times = []
        for row in rows:
            if isinstance(row, dict) and row.get("t") is not None:
                try:
                    page_times.append(parse_timestamp(row["t"]))
                except (TypeError, ValueError, OverflowError):
                    continue
        if not page_times:
            raise RuntimeError(
                "XT returned candle rows but none contained a valid timestamp. "
                f"First row: {str(rows[0])[:300]}"
            )

        newest = max(page_times)
        next_cursor = newest + minute
        if next_cursor <= cursor:
            # XT may omit the final requested candle even when the requested
            # endTime is the last minute of the range. Stop pagination only at
            # that exact terminal boundary; validate_data() will still enforce
            # MIN_COVERAGE and reject materially incomplete datasets.
            if cursor >= end - minute:
                LOG.warning(
                    "XT did not return the final requested candle at %s "
                    "(newest received: %s). Ending pagination; data coverage "
                    "will be checked before running the backtest.",
                    cursor,
                    newest,
                )
                break
            raise RuntimeError(
                f"Pagination stalled at {cursor}; newest candle was {newest}. "
                "Stopping to avoid an infinite loop."
            )
        cursor = next_cursor
        if page_number % 10 == 0:
            LOG.info("Downloaded %s rows; next page starts %s", len(all_rows), cursor)
        time.sleep(0.12)

    if not all_rows:
        raise RuntimeError("XT returned zero candles for the requested period.")

    df = pd.DataFrame(all_rows)
    required = ["t", "o", "h", "l", "c"]
    missing = [col for col in required if col not in df.columns]
    if missing:
        raise RuntimeError(f"XT candle response is missing columns: {missing}")

    raw_ts = pd.to_numeric(df["t"], errors="coerce")
    raw_ts.loc[raw_ts.abs() < 10_000_000_000] *= 1000
    df["timestamp"] = pd.to_datetime(raw_ts, unit="ms", utc=True, errors="coerce")

    for col in ("o", "h", "l", "c", "a", "v"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        else:
            df[col] = np.nan

    df = df.rename(columns={
        "o": "open", "h": "high", "l": "low", "c": "close",
        "a": "volume", "v": "turnover",
    })
    df = df[["timestamp", "open", "high", "low", "close", "volume", "turnover"]]
    df = df.dropna(subset=["timestamp", "open", "high", "low", "close"])
    df = df.drop_duplicates(subset=["timestamp"], keep="last")
    df = df.sort_values("timestamp").reset_index(drop=True)
    df = df[(df["timestamp"] >= start) & (df["timestamp"] < end)].copy()

    if df.empty:
        raise RuntimeError("No valid candles remained after timestamp filtering.")
    return df.reset_index(drop=True)


def validate_data(df: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> dict:
    expected = int((end - start).total_seconds() // 60)
    observed = int(df["timestamp"].nunique())
    gaps = df["timestamp"].diff().dt.total_seconds().div(60)
    gap_count = int((gaps > 1).sum())
    ohlc = df[["open", "high", "low", "close"]]
    bad_mask = (
        (df["high"] < ohlc[["open", "close", "low"]].max(axis=1))
        | (df["low"] > ohlc[["open", "close", "high"]].min(axis=1))
        | (ohlc <= 0).any(axis=1)
        | (df["high"] < df["low"])
    )
    bad = int(bad_mask.sum())
    coverage = observed / expected * 100 if expected else 0.0
    report = {
        "requested_start_utc": start.isoformat(),
        "requested_end_utc_exclusive": end.isoformat(),
        "expected_minutes": expected,
        "observed_candles": observed,
        "coverage_pct": round(coverage, 3),
        "missing_minutes_approx": max(expected - observed, 0),
        "time_gaps_count": gap_count,
        "invalid_ohlc_rows": bad,
        "first_candle_utc": df["timestamp"].min().isoformat(),
        "last_candle_utc": df["timestamp"].max().isoformat(),
    }
    (OUT / "data_quality.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    if bad:
        raise RuntimeError(f"Data contains {bad} invalid OHLC rows.")
    if coverage < MIN_COVERAGE:
        raise RuntimeError(
            f"Data coverage is {coverage:.3f}% (required {MIN_COVERAGE:.2f}%). "
            "No performance report will be published from incomplete data. "
            "See output/data_quality.json."
        )
    return report


def candle_engulfing(prev: pd.Series, cur: pd.Series):
    """Directional body reversal used by the original strategy definition."""
    prev_bear = prev.close < prev.open
    prev_bull = prev.close > prev.open
    cur_bull = cur.close > cur.open
    cur_bear = cur.close < cur.open
    if prev_bear and cur_bull and cur.close >= prev.open:
        return "LONG"
    if prev_bull and cur_bear and cur.close <= prev.open:
        return "SHORT"
    return None


def make_sessions(df: pd.DataFrame) -> list[dict]:
    sessions = []
    first_day = df.timestamp.min().date()
    last_day = df.timestamp.max().date()
    for day in pd.date_range(first_day, last_day, freq="D"):
        d = day.date()
        for name, zone, hour, minute in (
            ("London", LONDON, 8, 0),
            ("New_York", NEW_YORK, 9, 30),
        ):
            local = datetime(d.year, d.month, d.day, hour, minute, tzinfo=zone)
            start_utc = pd.Timestamp(local.astimezone(UTC))
            if df.timestamp.min() <= start_utc < df.timestamp.max():
                sessions.append({"session": name, "start": start_utc})
    return sorted(sessions, key=lambda x: x["start"])


def idx_at_or_after(df: pd.DataFrame, ts: pd.Timestamp) -> int:
    return int(df.timestamp.searchsorted(ts, side="left"))


def candidate_from_signal(df, signal_i, direction, structural_sl, reason):
    entry_i = signal_i + 1
    if entry_i >= len(df):
        return None
    raw_open = float(df.iloc[entry_i].open)
    entry = raw_open * (1 + SLIPPAGE if direction == "LONG" else 1 - SLIPPAGE)
    raw_dist = abs(entry - float(structural_sl))
    if not np.isfinite(raw_dist) or raw_dist <= 0:
        return None
    final_dist = raw_dist * (1 + STOP_BUFFER)
    sl = entry - final_dist if direction == "LONG" else entry + final_dist
    return {
        "signal_i": signal_i, "entry_i": entry_i,
        "signal_time": df.iloc[signal_i].timestamp,
        "entry_time": df.iloc[entry_i].timestamp,
        "direction": direction, "entry": entry,
        "structural_sl": float(structural_sl), "sl": sl,
        "stop_distance": final_dist, "reason": reason,
    }


def get_candidate(df, session, strategy, orb_minutes=5):
    start = session["start"]
    i0 = idx_at_or_after(df, start)
    if i0 >= len(df) or df.iloc[i0].timestamp != start:
        return None
    end_i = min(
        idx_at_or_after(df, start + pd.Timedelta(minutes=WINDOW_MINUTES)),
        len(df),
    )
    if end_i <= i0:
        return None

    if strategy == "First_Candle_Direction":
        candle = df.iloc[i0]
        if candle.close == candle.open:
            return None
        direction = "LONG" if candle.close > candle.open else "SHORT"
        stop = candle.low if direction == "LONG" else candle.high
        return candidate_from_signal(
            df, i0, direction, stop, "First candle direction"
        )

    if strategy == "First_Engulfing":
        for i in range(i0 + 1, end_i):
            direction = candle_engulfing(df.iloc[i - 1], df.iloc[i])
            if direction:
                stop = df.iloc[i].low if direction == "LONG" else df.iloc[i].high
                return candidate_from_signal(
                    df, i, direction, stop, "First directional body engulfing"
                )
        return None

    if strategy.startswith("ORB_"):
        n = orb_minutes
        if i0 + n >= end_i:
            return None
        opening = df.iloc[i0:i0 + n]
        high, low = opening.high.max(), opening.low.min()
        for i in range(i0 + n, end_i):
            candle = df.iloc[i]
            if candle.close > high:
                return candidate_from_signal(
                    df, i, "LONG", low, f"ORB {n}m close breakout"
                )
            if candle.close < low:
                return candidate_from_signal(
                    df, i, "SHORT", high, f"ORB {n}m close breakout"
                )
        return None

    if strategy == "Liquidity_Sweep_Engulfing":
        pre_start = start - pd.Timedelta(minutes=30)
        pre_i = idx_at_or_after(df, pre_start)
        if pre_i >= i0 or df.iloc[pre_i].timestamp != pre_start:
            return None
        pre = df.iloc[pre_i:i0]
        if len(pre) != 30:
            return None
        ref_high, ref_low = pre.high.max(), pre.low.min()
        sweep_dir, extreme = None, None
        for i in range(i0, end_i):
            candle = df.iloc[i]
            if sweep_dir is None:
                if candle.low < ref_low and candle.close > ref_low:
                    sweep_dir, extreme = "LONG", candle.low
                elif candle.high > ref_high and candle.close < ref_high:
                    sweep_dir, extreme = "SHORT", candle.high
                continue
            if sweep_dir == "LONG":
                extreme = min(extreme, candle.low)
                if candle_engulfing(df.iloc[i - 1], candle) == "LONG":
                    return candidate_from_signal(
                        df, i, "LONG", extreme, "Low sweep + bullish engulfing"
                    )
            else:
                extreme = max(extreme, candle.high)
                if candle_engulfing(df.iloc[i - 1], candle) == "SHORT":
                    return candidate_from_signal(
                        df, i, "SHORT", extreme, "High sweep + bearish engulfing"
                    )
        return None
    raise ValueError(f"Unknown strategy: {strategy}")


def simulate_trade(df, candidate, rr, equity):
    entry_i = candidate["entry_i"]
    direction, entry = candidate["direction"], candidate["entry"]
    sl, dist = candidate["sl"], candidate["stop_distance"]
    risk_cash = equity * RISK_PCT
    if risk_cash <= 0 or dist <= 0:
        return None, "invalid_risk_or_stop"
    qty = risk_cash / dist
    notional = qty * entry
    margin = notional / LEVERAGE
    if margin > equity:
        return None, "insufficient_margin"

    sign = 1 if direction == "LONG" else -1
    tp = entry + dist * rr if direction == "LONG" else entry - dist * rr
    exit_price = exit_i = exit_reason = None

    for j in range(entry_i, len(df)):
        bar = df.iloc[j]
        if direction == "LONG":
            if bar.open <= sl:
                exit_price, exit_i, exit_reason = float(bar.open), j, "SL_gap"
            elif bar.open >= tp:
                exit_price, exit_i, exit_reason = float(bar.open), j, "TP_gap"
            else:
                hit_sl, hit_tp = bar.low <= sl, bar.high >= tp
                if hit_sl and hit_tp:
                    exit_price, exit_i, exit_reason = sl, j, "SL_and_TP_same_candle_assume_SL"
                elif hit_sl:
                    exit_price, exit_i, exit_reason = sl, j, "SL"
                elif hit_tp:
                    exit_price, exit_i, exit_reason = tp, j, "TP"
        else:
            if bar.open >= sl:
                exit_price, exit_i, exit_reason = float(bar.open), j, "SL_gap"
            elif bar.open <= tp:
                exit_price, exit_i, exit_reason = float(bar.open), j, "TP_gap"
            else:
                hit_sl, hit_tp = bar.high >= sl, bar.low <= tp
                if hit_sl and hit_tp:
                    exit_price, exit_i, exit_reason = sl, j, "SL_and_TP_same_candle_assume_SL"
                elif hit_sl:
                    exit_price, exit_i, exit_reason = sl, j, "SL"
                elif hit_tp:
                    exit_price, exit_i, exit_reason = tp, j, "TP"
        if exit_i is not None:
            break

    base = {
        **candidate, "rr": rr, "equity_before": equity, "risk_cash": risk_cash,
        "qty": qty, "notional": notional, "margin": margin, "tp": tp,
    }
    if exit_i is None:
        return {
            **base, "exit_time": None, "exit_price": None, "gross_pnl": None,
            "fees": None, "funding": 0.0, "net_pnl": None, "result": "OPEN",
            "r_multiple": None, "exit_reason": "OPEN_AT_END_OF_DATA",
            "duration_min": None,
        }, None

    raw_exit = float(exit_price)
    actual_exit = raw_exit * (1 - SLIPPAGE if direction == "LONG" else 1 + SLIPPAGE)
    gross = sign * (actual_exit - entry) * qty
    fees = (entry * qty + actual_exit * qty) * TAKER_FEE
    net = gross - fees
    duration = (df.iloc[exit_i].timestamp - candidate["entry_time"]).total_seconds() / 60
    return {
        **base, "exit_time": df.iloc[exit_i].timestamp, "exit_price": actual_exit,
        "gross_pnl": gross, "fees": fees, "funding": 0.0, "net_pnl": net,
        "result": "WIN" if net > 0 else "LOSS", "r_multiple": net / risk_cash,
        "exit_reason": exit_reason, "duration_min": duration,
    }, None


def run_combined_sessions(df, sessions, strategy, rr, orb_minutes=5):
    equity = INITIAL_EQUITY
    trades, skipped, opportunities = [], [], []
    last_exit_time = None
    for session in sessions:
        candidate = get_candidate(df, session, strategy, orb_minutes)
        if candidate is None:
            continue
        opportunities.append({
            "session": session["session"], "signal_time": candidate["signal_time"],
            "entry_time": candidate["entry_time"], "direction": candidate["direction"],
            "reason": candidate["reason"],
        })
        if last_exit_time is not None and candidate["entry_time"] <= last_exit_time:
            skipped.append({
                "session": session["session"], "signal_time": candidate["signal_time"],
                "entry_time": candidate["entry_time"],
                "reason": "previous_position_still_open",
            })
            continue

        trade, reason = simulate_trade(df, candidate, rr, equity)
        if reason:
            skipped.append({
                "session": session["session"], "signal_time": candidate["signal_time"],
                "entry_time": candidate["entry_time"], "reason": reason,
            })
            continue

        zone = LONDON if session["session"] == "London" else NEW_YORK
        trade["session"] = session["session"]
        trade["strategy"] = strategy
        trade["date_local"] = candidate["entry_time"].tz_convert(zone).date().isoformat()
        trade["entry_time_local"] = candidate["entry_time"].tz_convert(zone).isoformat()
        trade["entry_time_utc"] = candidate["entry_time"].isoformat()
        if trade["result"] != "OPEN":
            equity += trade["net_pnl"]
            last_exit_time = trade["exit_time"]
        else:
            last_exit_time = pd.Timestamp.max.tz_localize("UTC")
        trade["equity_after"] = equity if trade["result"] != "OPEN" else None
        trades.append(trade)
    return trades, skipped, opportunities


def summarize(trades):
    closed = [t for t in trades if t["result"] in ("WIN", "LOSS")]
    pnls = np.array([t["net_pnl"] for t in closed], dtype=float)
    wins, losses = pnls[pnls > 0], pnls[pnls < 0]
    pf = (
        float(wins.sum() / abs(losses.sum()))
        if len(losses) and abs(losses.sum())
        else (float("inf") if len(wins) else None)
    )
    equity_curve = [INITIAL_EQUITY]
    for trade in closed:
        equity_curve.append(equity_curve[-1] + float(trade["net_pnl"]))
    peaks = np.maximum.accumulate(equity_curve)
    drawdown = np.array(equity_curve) - peaks
    drawdown_pct = np.divide(
        drawdown, peaks, out=np.zeros_like(drawdown), where=peaks != 0
    ) * 100
    ending = float(equity_curve[-1])
    return {
        "opportunities": len(trades),
        "closed_trades": len(closed),
        "open_trades": len(trades) - len(closed),
        "wins": int((pnls > 0).sum()),
        "losses": int((pnls <= 0).sum()),
        "win_rate_pct": round(float((pnls > 0).mean() * 100), 2) if len(closed) else None,
        "profit_factor": (
            round(pf, 4) if pf is not None and math.isfinite(pf)
            else ("INF" if pf is not None else None)
        ),
        "net_profit_usd": round(float(pnls.sum()), 4),
        "ending_equity": round(ending, 4),
        "net_return_pct": round((ending / INITIAL_EQUITY - 1) * 100, 3),
        "expectancy_r": round(float(np.mean([t["r_multiple"] for t in closed])), 4) if closed else None,
        "max_drawdown_usd": round(float(abs(drawdown.min())), 4),
        "max_drawdown_pct": round(float(abs(drawdown_pct.min())), 3),
        "total_fees_usd": round(float(sum(t.get("fees") or 0 for t in closed)), 4),
        "long_trades": sum(t["direction"] == "LONG" for t in closed),
        "short_trades": sum(t["direction"] == "SHORT" for t in closed),
        "avg_duration_min": round(float(np.mean([t["duration_min"] for t in closed])), 2) if closed else None,
    }


def write_outputs(df, quality, start, end):
    sessions = make_sessions(df)
    all_trades, all_skipped, all_opportunities, summaries = [], [], [], []
    strategies = [
        ("First_Engulfing", 5), ("First_Candle_Direction", 5),
        ("ORB_5m", 5), ("ORB_15m", 15), ("ORB_30m", 30),
        ("Liquidity_Sweep_Engulfing", 5),
    ]

    for strategy, orb_n in strategies:
        for rr in (2, 3):
            trades, skipped, opportunities = run_combined_sessions(
                df, sessions, strategy, rr, orb_n
            )
            test_id = f"{strategy}_London+NewYork_RR{rr}"
            for trade in trades:
                trade["test_id"] = test_id
            all_skipped.extend({**x, "strategy": strategy, "rr": rr} for x in skipped)
            all_opportunities.extend(
                {**x, "strategy": strategy, "rr": rr} for x in opportunities
            )
            all_trades.extend(trades)
            summaries.append({
                "test_id": test_id, "strategy": strategy,
                "sessions": "London+New_York", "rr": rr, **summarize(trades),
            })
            for session_name in ("London", "New_York"):
                subset = [t for t in trades if t["session"] == session_name]
                summaries.append({
                    "test_id": f"{test_id}_{session_name}_attribution",
                    "strategy": strategy, "sessions": f"{session_name}_attribution",
                    "rr": rr, **summarize(subset),
                })

    trades_df = pd.DataFrame(all_trades)
    if trades_df.empty:
        trades_df = pd.DataFrame(columns=[
            "test_id", "strategy", "session", "direction", "entry_time",
            "exit_time", "entry", "exit_price", "net_pnl", "result",
        ])
    trades_df.to_csv(OUT / "all_trades.csv", index=False)

    summary_df = pd.DataFrame(summaries)
    summary_df.to_csv(OUT / "summary.csv", index=False)
    (OUT / "summary.json").write_text(
        json.dumps(summaries, indent=2, default=str), encoding="utf-8"
    )
    pd.DataFrame(all_skipped).to_csv(OUT / "skipped_trades.csv", index=False)
    pd.DataFrame(all_opportunities).to_csv(OUT / "all_opportunities.csv", index=False)
    df.to_csv(OUT / "xt_btcusdt_1m.csv", index=False)

    if not trades_df.empty:
        for test_id, group in trades_df.groupby("test_id"):
            closed = group[group.result.isin(["WIN", "LOSS"])].sort_values("exit_time")
            if closed.empty:
                continue
            curve = [INITIAL_EQUITY]
            for pnl in closed.net_pnl:
                curve.append(curve[-1] + float(pnl))
            plt.figure(figsize=(10, 4))
            plt.plot(range(len(curve)), curve)
            plt.title(f"{test_id} Equity Curve")
            plt.xlabel("Closed trade number")
            plt.ylabel("Equity (USD)")
            plt.grid(True, alpha=0.25)
            plt.tight_layout()
            plt.savefig(OUT / f"equity_{test_id}.png", dpi=140)
            plt.close()

    config = {
        "symbol": SYMBOL, "interval": INTERVAL,
        "start_utc": start.isoformat(), "end_utc_exclusive": end.isoformat(),
        "initial_equity_per_strategy_rr_experiment": INITIAL_EQUITY,
        "risk_pct": RISK_PCT, "leverage": LEVERAGE,
        "taker_fee_per_side": TAKER_FEE, "slippage_per_side": SLIPPAGE,
        "stop_buffer": STOP_BUFFER, "window_minutes": WINDOW_MINUTES,
        "minimum_data_coverage_pct": MIN_COVERAGE,
        "sessions": {
            "London": "08:00 Europe/London",
            "New_York": "09:30 America/New_York",
        },
        "account_model": (
            "London and New York share chronological equity and one-position lock "
            "within each strategy+RR experiment. Different strategies and RR tests "
            "are separate experiments."
        ),
        "funding": "NOT INCLUDED",
        "execution": (
            "Entry next candle open with adverse slippage. If SL and TP are touched "
            "in one candle, SL is assumed first. Gap exits use candle open."
        ),
    }
    (OUT / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    report = [
        "# XT BTCUSDT 1m Backtest Report",
        "",
        "> Research/backtesting output only. Not financial advice or a guarantee of future results.",
        "",
        "## Configuration",
        "",
        "```json",
        json.dumps(config, indent=2),
        "```",
        "",
        "## Data quality",
        "",
        "```json",
        json.dumps(quality, indent=2),
        "```",
        "",
        "## Results",
        "",
        summary_df.to_markdown(index=False),
        "",
        "## Execution notes",
        "",
        f"- Raw opportunities: {len(all_opportunities)}",
        f"- Executed trades: {len(all_trades)}",
        f"- Skipped candidates: {len(all_skipped)}",
        "- Funding fees are not included.",
        "- See all_opportunities.csv and skipped_trades.csv for the audit trail.",
        "",
    ]
    (OUT / "REPORT.md").write_text("\n".join(report), encoding="utf-8")
    return summary_df, len(all_trades), len(all_skipped), len(all_opportunities)


def parse_utc_date(value: str, label: str) -> pd.Timestamp:
    try:
        ts = pd.Timestamp(value)
    except Exception as exc:
        raise ValueError(f"Invalid {label}: {value!r}") from exc
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def main():
    parser = argparse.ArgumentParser(description="XT BTCUSDT session backtester")
    parser.add_argument("--start", default=START_DATE, help="Start date/time in UTC")
    parser.add_argument("--end", default=END_DATE, help="Exclusive end date/time in UTC")
    args = parser.parse_args()

    if INITIAL_EQUITY <= 0:
        raise ValueError("INITIAL_EQUITY must be greater than zero.")
    if not 0 < RISK_PCT <= 1:
        raise ValueError("RISK_PCT must be in the range (0, 1].")
    if LEVERAGE <= 0:
        raise ValueError("LEVERAGE must be greater than zero.")
    if TAKER_FEE < 0 or SLIPPAGE < 0 or STOP_BUFFER < 0:
        raise ValueError("Fees, slippage and stop buffer cannot be negative.")
    if WINDOW_MINUTES <= 0:
        raise ValueError("WINDOW_MINUTES must be positive.")

    start = parse_utc_date(args.start, "start date")
    end = parse_utc_date(args.end, "end date")
    if end <= start:
        raise ValueError("End date must be later than start date (end is exclusive).")

    LOG.info("Downloading %s %s from %s to %s", SYMBOL, INTERVAL, start, end)
    df = fetch_klines(start, end)
    quality = validate_data(df, start, end)
    LOG.info(
        "Data received: %s candles, %.3f%% coverage",
        len(df), quality["coverage_pct"],
    )
    summary, trade_count, skipped_count, opportunity_count = write_outputs(
        df, quality, start, end
    )
    print("\nBACKTEST COMPLETE")
    print(summary.to_string(index=False))
    print(f"\nRaw opportunities: {opportunity_count}")
    print(f"Executed trades: {trade_count}")
    print(f"Skipped candidates: {skipped_count}")
    print(f"Files saved in: {OUT.resolve()}")


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    try:
        main()
    except Exception as exc:
        LOG.exception("BACKTEST FAILED: %s", exc)
        sys.exit(1)
