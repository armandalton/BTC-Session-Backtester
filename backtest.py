#!/usr/bin/env python3
"""XT BTCUSDT 1m session-strategy backtest.

London and New York are processed chronologically against one shared equity
curve PER strategy and RR scenario. Each strategy/RR pair is a separate
experiment so results remain comparable.
"""
from __future__ import annotations

import os, sys, time, json, math, argparse
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import pandas as pd
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

BASE_URL = "https://fapi.xt.com/future/market/v1/public/q/kline"
SYMBOL = os.getenv("SYMBOL", "btc_usdt")
INTERVAL = "1m"
LIMIT = 1500
INITIAL_EQUITY = float(os.getenv("INITIAL_EQUITY", "200"))
RISK_PCT = float(os.getenv("RISK_PCT", "0.025"))
LEVERAGE = float(os.getenv("LEVERAGE", "10"))
TAKER_FEE = float(os.getenv("TAKER_FEE", "0.0005"))
SLIPPAGE = float(os.getenv("SLIPPAGE", "0.0001"))
STOP_BUFFER = float(os.getenv("STOP_BUFFER", "0.01"))
WINDOW_MINUTES = int(os.getenv("WINDOW_MINUTES", "90"))
START_DATE = os.getenv("START_DATE", "2026-10-03")
END_DATE = os.getenv("END_DATE", "2026-12-03")
OUT = Path("output")
OUT.mkdir(exist_ok=True)

UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")
NEW_YORK = ZoneInfo("America/New_York")


def utc_ms(ts):
    return int(ts.timestamp() * 1000)


def fetch_klines(start, end):
    sess = requests.Session()
    sess.headers["User-Agent"] = "Mozilla/5.0 XT-Backtest/2.0"
    rows_all = []
    cursor = start
    step = pd.Timedelta(minutes=1)
    while cursor < end:
        chunk_end = min(cursor + step * (LIMIT - 1), end - step)
        params = {"symbol": SYMBOL, "interval": INTERVAL,
                  "startTime": utc_ms(cursor), "endTime": utc_ms(chunk_end),
                  "limit": LIMIT}
        payload = None
        last_error = None
        for attempt in range(6):
            try:
                response = sess.get(BASE_URL, params=params, timeout=30)
                if response.status_code == 429:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                response.raise_for_status()
                payload = response.json()
                break
            except Exception as exc:
                last_error = exc
                time.sleep(min(2 ** attempt, 15))
        if payload is None:
            raise RuntimeError(f"XT API request failed at {cursor}: {last_error}")
        if payload.get("returnCode", 0) not in (0, "0", None):
            raise RuntimeError(f"XT API error: {payload}")
        rows = payload.get("result")
        if not isinstance(rows, list):
            raise RuntimeError(f"Unexpected XT response schema: {str(payload)[:500]}")
        if not rows:
            cursor = chunk_end + step
            continue
        rows_all.extend(rows)
        ts_values = []
        for row in rows:
            try:
                t = int(row["t"])
                if t < 10_000_000_000:
                    t *= 1000
                ts_values.append(t)
            except Exception:
                pass
        if not ts_values:
            raise RuntimeError("XT response contained no usable timestamps.")
        next_cursor = pd.to_datetime(max(ts_values), unit="ms", utc=True) + step
        if next_cursor <= cursor:
            raise RuntimeError("Pagination did not advance.")
        cursor = next_cursor
        time.sleep(0.08)

    if not rows_all:
        raise RuntimeError("XT returned zero candles.")
    df = pd.DataFrame(rows_all)
    df["timestamp"] = pd.to_numeric(df["t"], errors="coerce")
    df.loc[df.timestamp < 10_000_000_000, "timestamp"] *= 1000
    df["timestamp"] = pd.to_datetime(df.timestamp, unit="ms", utc=True)
    for col in ["o", "h", "l", "c", "a", "v"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.rename(columns={"o":"open", "h":"high", "l":"low", "c":"close",
                            "a":"volume", "v":"turnover"})
    df = df[["timestamp","open","high","low","close","volume","turnover"]]
    df = df.dropna(subset=["timestamp","open","high","low","close"])
    df = df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    df = df[(df.timestamp >= start) & (df.timestamp < end)].copy()
    if df.empty:
        raise RuntimeError("No candles remained after timestamp filtering.")
    return df


def validate_data(df, start, end):
    expected = int((end-start).total_seconds() // 60)
    observed = len(df)
    gaps = df.timestamp.diff().dt.total_seconds().div(60)
    gap_count = int((gaps > 1).sum())
    bad = int(((df.high < df[["open","close","low"]].max(axis=1)) |
               (df.low > df[["open","close","high"]].min(axis=1)) |
               (df[["open","high","low","close"]] <= 0).any(axis=1)).sum())
    report = {
        "requested_start_utc": str(start), "requested_end_utc_exclusive": str(end),
        "expected_minutes": expected, "observed_candles": observed,
        "coverage_pct": round(observed/expected*100, 3) if expected else 0,
        "missing_minutes_approx": max(expected-observed, 0),
        "time_gaps_count": gap_count, "invalid_ohlc_rows": bad,
        "first_candle_utc": str(df.timestamp.min()),
        "last_candle_utc": str(df.timestamp.max())
    }
    (OUT/"data_quality.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if bad:
        raise RuntimeError(f"Invalid OHLC rows: {bad}")
    if report["coverage_pct"] < 98:
        raise RuntimeError(f"Data coverage only {report['coverage_pct']}%; stopping.")
    return report


def candle_engulfing(prev, cur):
    """Directional body reversal, intentionally NOT full two-sided engulfing.

    Bullish: previous candle bearish, current candle bullish, and current close
    reaches/passes the previous candle's OPEN. Current open need not be below
    previous close. Wicks are ignored.
    Bearish: exact inverse.
    """
    prev_bear = prev.close < prev.open
    prev_bull = prev.close > prev.open
    cur_bull = cur.close > cur.open
    cur_bear = cur.close < cur.open
    if prev_bear and cur_bull and cur.close >= prev.open:
        return "LONG"
    if prev_bull and cur_bear and cur.close <= prev.open:
        return "SHORT"
    return None


def make_sessions(df):
    sessions = []
    start_day = df.timestamp.min().date()
    end_day = df.timestamp.max().date()
    for day in pd.date_range(start_day, end_day, freq="D"):
        d = day.date()
        for name, zone, hour, minute in [
            ("London", LONDON, 8, 0),
            ("New_York", NEW_YORK, 9, 30)
        ]:
            local = datetime(d.year, d.month, d.day, hour, minute, tzinfo=zone)
            start_utc = pd.Timestamp(local.astimezone(UTC))
            if df.timestamp.min() <= start_utc < df.timestamp.max():
                sessions.append({"session": name, "start": start_utc})
    return sorted(sessions, key=lambda x: x["start"])


def idx_at_or_after(df, ts):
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
    sl = entry-final_dist if direction == "LONG" else entry+final_dist
    return {
        "signal_i": signal_i, "entry_i": entry_i,
        "signal_time": df.iloc[signal_i].timestamp,
        "entry_time": df.iloc[entry_i].timestamp,
        "direction": direction, "entry": entry,
        "structural_sl": float(structural_sl), "sl": sl,
        "stop_distance": final_dist, "reason": reason
    }


def get_candidate(df, session, strategy, orb_minutes=5):
    start = session["start"]
    i0 = idx_at_or_after(df, start)
    if i0 >= len(df) or df.iloc[i0].timestamp != start:
        return None
    end_i = min(idx_at_or_after(df, start + pd.Timedelta(minutes=WINDOW_MINUTES)), len(df))
    if end_i <= i0:
        return None

    if strategy == "First_Candle_Direction":
        c = df.iloc[i0]
        if c.close == c.open:  # A true doji has no direction, so no LONG/SHORT exists.
            return None
        direction = "LONG" if c.close > c.open else "SHORT"
        sl = c.low if direction == "LONG" else c.high
        return candidate_from_signal(df, i0, direction, sl, "First candle direction (no body-size filter)")

    if strategy == "First_Engulfing":
        for i in range(i0+1, end_i):
            direction = candle_engulfing(df.iloc[i-1], df.iloc[i])
            if direction:
                sl = df.iloc[i].low if direction == "LONG" else df.iloc[i].high
                return candidate_from_signal(df, i, direction, sl, "First directional body engulfing")
        return None

    if strategy.startswith("ORB_"):
        n = orb_minutes
        if i0+n >= len(df):
            return None
        opening = df.iloc[i0:i0+n]
        hi, lo = opening.high.max(), opening.low.min()
        for i in range(i0+n, end_i):
            c = df.iloc[i]
            if c.close > hi:
                return candidate_from_signal(df, i, "LONG", lo, f"ORB {n}m close breakout")
            if c.close < lo:
                return candidate_from_signal(df, i, "SHORT", hi, f"ORB {n}m close breakout")
        return None

    if strategy == "Liquidity_Sweep_Engulfing":
        pre_start = start-pd.Timedelta(minutes=30)
        pre_i = idx_at_or_after(df, pre_start)
        if pre_i >= i0 or df.iloc[pre_i].timestamp != pre_start:
            return None
        pre = df.iloc[pre_i:i0]
        if len(pre) != 30:
            return None
        ref_hi, ref_lo = pre.high.max(), pre.low.min()
        sweep_dir, extreme = None, None
        for i in range(i0, end_i):
            c = df.iloc[i]
            if sweep_dir is None:
                if c.low < ref_lo and c.close > ref_lo:
                    sweep_dir, extreme = "LONG", c.low
                elif c.high > ref_hi and c.close < ref_hi:
                    sweep_dir, extreme = "SHORT", c.high
                continue
            if sweep_dir == "LONG":
                extreme = min(extreme, c.low)
                if candle_engulfing(df.iloc[i-1], c) == "LONG":
                    return candidate_from_signal(df, i, "LONG", extreme, "Low sweep + directional bullish engulfing")
            else:
                extreme = max(extreme, c.high)
                if candle_engulfing(df.iloc[i-1], c) == "SHORT":
                    return candidate_from_signal(df, i, "SHORT", extreme, "High sweep + directional bearish engulfing")
        return None
    return None


def simulate_trade(df, candidate, rr, equity):
    entry_i = candidate["entry_i"]
    direction, entry = candidate["direction"], candidate["entry"]
    sl, dist = candidate["sl"], candidate["stop_distance"]
    risk_cash = equity*RISK_PCT
    qty = risk_cash/dist
    notional = qty*entry
    margin = notional/LEVERAGE
    if margin > equity:
        return None, "insufficient_margin"
    sign = 1 if direction == "LONG" else -1
    tp = entry+dist*rr if direction == "LONG" else entry-dist*rr
    exit_price = exit_i = exit_reason = None
    for j in range(entry_i, len(df)):
        bar = df.iloc[j]
        # If a bar opens beyond a stop/target, model the open as the executable price.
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

    base = {**candidate, "rr": rr, "equity_before": equity, "risk_cash": risk_cash,
            "qty": qty, "notional": notional, "margin": margin, "tp": tp}
    if exit_i is None:
        return {**base, "exit_time": None, "exit_price": None, "gross_pnl": None,
                "fees": None, "funding": 0.0, "net_pnl": None, "result": "OPEN",
                "r_multiple": None, "exit_reason": "OPEN_AT_END_OF_DATA",
                "duration_min": None}, None

    raw_exit = float(exit_price)
    actual_exit = raw_exit*(1-SLIPPAGE if direction == "LONG" else 1+SLIPPAGE)
    gross = sign*(actual_exit-entry)*qty
    fees = (entry*qty+actual_exit*qty)*TAKER_FEE
    net = gross-fees
    duration = (df.iloc[exit_i].timestamp-candidate["entry_time"]).total_seconds()/60
    return {**base, "exit_time": df.iloc[exit_i].timestamp, "exit_price": actual_exit,
            "gross_pnl": gross, "fees": fees, "funding": 0.0, "net_pnl": net,
            "result": "WIN" if net > 0 else "LOSS", "r_multiple": net/risk_cash,
            "exit_reason": exit_reason, "duration_min": duration}, None


def run_combined_sessions(df, sessions, strategy, rr, orb_minutes=5):
    """One shared equity and one-position rule across London + New York."""
    equity = INITIAL_EQUITY
    trades, skipped, opportunities = [], [], []
    last_exit_time = None
    for s in sessions:  # already chronological, both sessions mixed together
        candidate = get_candidate(df, s, strategy, orb_minutes)
        if candidate is None:
            continue
        opportunities.append({"session": s["session"], "signal_time": candidate["signal_time"],
                              "entry_time": candidate["entry_time"], "direction": candidate["direction"],
                              "reason": candidate["reason"]})
        if last_exit_time is not None and candidate["entry_time"] <= last_exit_time:
            skipped.append({"session":s["session"], "signal_time":candidate["signal_time"],
                            "entry_time":candidate["entry_time"], "reason":"previous_position_still_open"})
            continue
        trade, reason = simulate_trade(df, candidate, rr, equity)
        if reason:
            skipped.append({"session":s["session"], "signal_time":candidate["signal_time"],
                            "entry_time":candidate["entry_time"], "reason":reason})
            continue
        zone = LONDON if s["session"] == "London" else NEW_YORK
        trade["session"] = s["session"]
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
    closed = [t for t in trades if t["result"] in ("WIN","LOSS")]
    pnls = np.array([t["net_pnl"] for t in closed], dtype=float)
    wins, losses = pnls[pnls > 0], pnls[pnls < 0]
    pf = float(wins.sum()/abs(losses.sum())) if len(losses) and abs(losses.sum()) else (float("inf") if len(wins) else None)
    eq = [INITIAL_EQUITY]
    for t in closed:
        eq.append(eq[-1]+float(t["net_pnl"]))
    peaks = np.maximum.accumulate(eq)
    dd = np.array(eq)-peaks
    dd_pct = np.divide(dd, peaks, out=np.zeros_like(dd), where=peaks != 0)*100
    return {
        "opportunities": len(trades), "closed_trades": len(closed),
        "open_trades": len(trades)-len(closed),
        "wins": int((pnls > 0).sum()), "losses": int((pnls <= 0).sum()),
        "win_rate_pct": round(float((pnls > 0).mean()*100),2) if len(closed) else None,
        "profit_factor": round(pf,4) if pf is not None and math.isfinite(pf) else ("INF" if pf is not None else None),
        "net_profit_usd": round(float(pnls.sum()),4),
        "ending_equity": round(float(eq[-1]),4),
        "net_return_pct": round(float((eq[-1]/INITIAL_EQUITY-1)*100),3),
        "expectancy_r": round(float(np.mean([t["r_multiple"] for t in closed])),4) if closed else None,
        "average_r": round(float(np.mean([t["r_multiple"] for t in closed])),4) if closed else None,
        "max_drawdown_usd": round(float(abs(dd.min())),4),
        "max_drawdown_pct": round(float(abs(dd_pct.min())),3),
        "total_fees_usd": round(float(sum(t.get("fees") or 0 for t in closed)),4),
        "long_trades": sum(t["direction"]=="LONG" for t in closed),
        "short_trades": sum(t["direction"]=="SHORT" for t in closed),
        "avg_duration_min": round(float(np.mean([t["duration_min"] for t in closed])),2) if closed else None
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default=START_DATE)
    parser.add_argument("--end", default=END_DATE, help="Exclusive end date, UTC")
    args = parser.parse_args()
    start, end = pd.Timestamp(args.start, tz="UTC"), pd.Timestamp(args.end, tz="UTC")
    if end <= start:
        raise ValueError("END_DATE must be after START_DATE")
    print(f"Downloading {SYMBOL} {INTERVAL} from {start} to {end} ...")
    df = fetch_klines(start, end)
    quality = validate_data(df, start, end)
    df.to_csv(OUT/"xt_btcusdt_1m.csv", index=False)
    sessions = make_sessions(df)
    all_trades, all_skipped, all_opportunities, summaries = [], [], [], []

    strategies = [
        ("First_Engulfing", 5), ("First_Candle_Direction", 5),
        ("ORB_5m", 5), ("ORB_15m", 15), ("ORB_30m", 30),
        ("Liquidity_Sweep_Engulfing", 5)
    ]

    # RR2 and RR3 are separate experiments. Within each experiment, London and
    # New York share one equity curve and one open-position lock for that strategy.
    for strategy, orb_n in strategies:
        for rr in (2, 3):
            trades, skipped, opportunities = run_combined_sessions(df, sessions, strategy, rr, orb_n)
            test_id = f"{strategy}_London+NewYork_RR{rr}"
            for t in trades:
                t["test_id"] = test_id
            for x in skipped:
                all_skipped.append({**x, "strategy":strategy, "rr":rr})
            for x in opportunities:
                all_opportunities.append({**x, "strategy":strategy, "rr":rr})
            all_trades.extend(trades)
            summaries.append({"test_id":test_id, "strategy":strategy, "sessions":"London+New_York",
                              "rr":rr, **summarize(trades)})

            # Per-session attribution; this is not a separate account/backtest.
            for session_name in ("London", "New_York"):
                subset = [t for t in trades if t["session"] == session_name]
                summaries.append({"test_id":test_id+"_"+session_name+"_attribution",
                                  "strategy":strategy, "sessions":session_name+"_attribution",
                                  "rr":rr, **summarize(subset)})

    trades_df = pd.DataFrame(all_trades)
    if not trades_df.empty:
        trades_df.to_csv(OUT/"all_trades.csv", index=False)
    summary_df = pd.DataFrame(summaries)
    summary_df.to_csv(OUT/"summary.csv", index=False)
    (OUT/"summary.json").write_text(json.dumps(summaries, indent=2, default=str), encoding="utf-8")
    pd.DataFrame(all_skipped).to_csv(OUT/"skipped_trades.csv", index=False)
    pd.DataFrame(all_opportunities).to_csv(OUT/"all_opportunities.csv", index=False)

    if not trades_df.empty:
        for test_id, group in trades_df.groupby("test_id"):
            closed = group[group.result.isin(["WIN","LOSS"])].sort_values("exit_time")
            if closed.empty:
                continue
            eq = [INITIAL_EQUITY]
            for pnl in closed.net_pnl:
                eq.append(eq[-1]+float(pnl))
            plt.figure(figsize=(10,4))
            plt.plot(range(len(eq)), eq)
            plt.title(test_id+" Equity Curve")
            plt.xlabel("Closed trade number")
            plt.ylabel("Equity (USD)")
            plt.grid(True, alpha=.25)
            plt.tight_layout()
            plt.savefig(OUT/f"equity_{test_id}.png", dpi=140)
            plt.close()

    config = {
        "symbol":SYMBOL, "interval":INTERVAL, "start":str(start), "end_exclusive":str(end),
        "initial_equity_per_strategy_rr_experiment":INITIAL_EQUITY,
        "risk_pct":RISK_PCT, "leverage":LEVERAGE, "taker_fee_per_side":TAKER_FEE,
        "slippage_per_side":SLIPPAGE, "stop_buffer_of_structural_distance":STOP_BUFFER,
        "window_minutes":WINDOW_MINUTES,
        "sessions":{"London":"08:00 Europe/London","New_York":"09:30 America/New_York"},
        "account_model":"London and New York share one chronological equity curve and one-position lock WITHIN each strategy+RR experiment. Different strategies and RR2/RR3 are separate experiments for fair comparison.",
        "engulfing_definition":"Directional body reversal: prior candle must be opposite color; current candle same direction; current close reaches/passes prior candle open. Current open need not engulf prior close; wicks ignored.",
        "first_candle":"No minimum body-size filter. Exact doji has no direction and is skipped.",
        "signals":"No extra quality/validity filters. Only base mechanical strategy conditions apply. Opportunities and execution blocks are separately recorded.",
        "funding":"NOT INCLUDED.",
        "execution":"Entry at next candle open with adverse slippage. SL assumed first if both SL and TP touched in same candle. Gap exits use candle open.",
        "margin":"If required initial margin exceeds current equity, candidate is logged as insufficient_margin."
    }
    (OUT/"config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    with open(OUT/"REPORT.md","w",encoding="utf-8") as f:
        f.write("# XT BTCUSDT 1m Backtest Report â Revised\n\n")
        f.write("## Configuration\n\n```json\n"+json.dumps(config,indent=2)+"\n```\n\n")
        f.write("## Data quality\n\n```json\n"+json.dumps(quality,indent=2)+"\n```\n\n")
        f.write("## Results\n\n"+summary_df.to_markdown(index=False)+"\n\n")
        f.write("## Execution notes\n")
        f.write(f"- Raw opportunities: {len(all_opportunities)}\n- Executed trades: {len(all_trades)}\n- Skipped candidates: {len(all_skipped)}\n")
        f.write("- See all_opportunities.csv and skipped_trades.csv for full audit trail.\n")
        f.write("- Funding fees are not included.\n")
    print("\nBACKTEST COMPLETE")
    print(summary_df.to_string(index=False))
    print(f"\nRaw opportunities: {len(all_opportunities)}")
    print(f"Executed trades: {len(all_trades)}")
    print(f"Skipped candidates: {len(all_skipped)}")
    print(f"Files saved in: {OUT.resolve()}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        raise