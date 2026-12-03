#!/usr/bin/env python3
# XT BTCUSDT Futures session strategy backtest
# Data: public XT futures kline API. No API key required.
from __future__ import annotations

import os, sys, time, json, math, argparse
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo
from pathlib import Path

import requests
import pandas as pd
import numpy as np
import matplotlib.pyplot as plt

BASE_URL = "https://fapi.xt.com/future/market/v1/public/q/kline"
SYMBOL = os.getenv("SYMBOL", "btc_usdt")
INTERVAL = "1m"
LIMIT = 1500
INITIAL_EQUITY = float(os.getenv("INITIAL_EQUITY", "200"))
RISK_PCT = float(os.getenv("RISK_PCT", "0.025"))
LEVERAGE = float(os.getenv("LEVERAGE", "10"))
# Defaults are transparent model assumptions; override through GitHub Actions env.
TAKER_FEE = float(os.getenv("TAKER_FEE", "0.0005"))       # 0.05% per side
SLIPPAGE = float(os.getenv("SLIPPAGE", "0.0001"))         # 0.01% adverse per side
STOP_BUFFER = float(os.getenv("STOP_BUFFER", "0.01"))     # 1% of structural stop distance
WINDOW_MINUTES = int(os.getenv("WINDOW_MINUTES", "90"))
START_DATE = os.getenv("START_DATE", "2026-10-03")
END_DATE = os.getenv("END_DATE", "2026-12-03")  # exclusive
OUT = Path("output")
OUT.mkdir(exist_ok=True)

UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")
NEW_YORK = ZoneInfo("America/New_York")


def utc_ms(ts: pd.Timestamp) -> int:
    return int(ts.timestamp() * 1000)


def fetch_klines(start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Fetch in <=1500 candle chunks. XT response fields: t,o,h,l,c,a,v."""
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0 XT-Backtest/1.0"})
    all_rows = []
    cursor = start
    expected_step = pd.Timedelta(minutes=1)
    while cursor < end:
        chunk_end = min(cursor + expected_step * (LIMIT - 1), end)
        params = {
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "startTime": utc_ms(cursor),
            "endTime": utc_ms(chunk_end),
            "limit": LIMIT,
        }
        last_error = None
        payload = None
        for attempt in range(6):
            try:
                resp = sess.get(BASE_URL, params=params, timeout=30)
                if resp.status_code == 429:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                resp.raise_for_status()
                payload = resp.json()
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
            # Empty page means the API returned no data for this interval.
            cursor = chunk_end + expected_step
            continue
        all_rows.extend(rows)
        times = []
        for r in rows:
            try:
                t = int(r["t"])
                # XT futures API timestamps are milliseconds; tolerate seconds defensively.
                if t < 10_000_000_000:
                    t *= 1000
                times.append(t)
            except Exception:
                pass
        if not times:
            raise RuntimeError("XT response contained no usable timestamps.")
        latest = max(times)
        next_cursor = pd.to_datetime(latest, unit="ms", utc=True) + expected_step
        if next_cursor <= cursor:
            raise RuntimeError("Pagination did not advance; stopping to avoid an infinite loop.")
        cursor = next_cursor
        time.sleep(0.08)

    if not all_rows:
        raise RuntimeError("XT returned zero candles for the requested period.")
    df = pd.DataFrame(all_rows)
    # XT documented response keys: t=timestamp, o/h/l/c=OHLC, a=base volume, v=turnover.
    df["timestamp"] = pd.to_numeric(df["t"], errors="coerce")
    # Handle possible seconds timestamps.
    df.loc[df["timestamp"] < 10_000_000_000, "timestamp"] *= 1000
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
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


def validate_data(df: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp):
    expected = int((end - start).total_seconds() // 60)
    observed = len(df)
    gaps = df.timestamp.diff().dt.total_seconds().div(60)
    gap_count = int((gaps > 1).sum())
    bad = int(((df.high < df[["open","close","low"]].max(axis=1)) |
               (df.low > df[["open","close","high"]].min(axis=1)) |
               (df[["open","high","low","close"]] <= 0).any(axis=1)).sum())
    coverage = observed / expected * 100 if expected else 0
    report = {
        "requested_start_utc": str(start), "requested_end_utc_exclusive": str(end),
        "expected_minutes": expected, "observed_candles": observed,
        "coverage_pct": round(coverage, 3), "missing_minutes_approx": max(expected-observed, 0),
        "time_gaps_count": gap_count, "invalid_ohlc_rows": bad,
        "first_candle_utc": str(df.timestamp.min()),
        "last_candle_utc": str(df.timestamp.max()),
    }
    (OUT / "data_quality.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if bad:
        raise RuntimeError(f"Invalid OHLC rows found: {bad}")
    if coverage < 98:
        raise RuntimeError(f"Data coverage only {coverage:.2f}%; refusing to publish misleading backtest.")
    return report


def candle_engulfing(prev, cur):
    prev_bear = prev.close < prev.open
    prev_bull = prev.close > prev.open
    bull = prev_bear and cur.close > cur.open and cur.open <= prev.close and cur.close >= prev.open
    bear = prev_bull and cur.close < cur.open and cur.open >= prev.close and cur.close <= prev.open
    return "LONG" if bull else ("SHORT" if bear else None)


def make_sessions(df):
    """Daily London 08:00 and New York 09:30 local sessions, DST-aware."""
    dates = pd.date_range(df.timestamp.min().floor("D") - pd.Timedelta(days=1),
                          df.timestamp.max().ceil("D") + pd.Timedelta(days=1), freq="D", tz="UTC")
    sessions = []
    seen = set()
    for d in dates:
        day = d.date()
        for name, zone, hour, minute in [
            ("London", LONDON, 8, 0),
            ("New_York", NEW_YORK, 9, 30),
        ]:
            local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            start_utc = pd.Timestamp(local.astimezone(UTC))
            key = (name, start_utc)
            if key not in seen and df.timestamp.min() <= start_utc < df.timestamp.max():
                sessions.append({"session": name, "start": start_utc})
                seen.add(key)
    return sorted(sessions, key=lambda x: x["start"])


def idx_at_or_after(df, ts):
    return int(df.timestamp.searchsorted(ts, side="left"))


def get_candidate(df, session, strategy, orb_minutes=5):
    """Return one candidate dict per strategy/session, or None."""
    start = session["start"]
    i0 = idx_at_or_after(df, start)
    if i0 >= len(df) or df.iloc[i0].timestamp != start:
        return None
    deadline = start + pd.Timedelta(minutes=WINDOW_MINUTES)
    end_i = idx_at_or_after(df, deadline)
    end_i = min(end_i, len(df))
    if end_i <= i0:
        return None

    if strategy == "First_Candle_Direction":
        if i0 + 1 >= len(df): return None
        c = df.iloc[i0]
        body = abs(c.close - c.open)
        if c.close == c.open or body / c.open < 0.00005:
            return None
        direction = "LONG" if c.close > c.open else "SHORT"
        struct_sl = c.low if direction == "LONG" else c.high
        return candidate_from_signal(df, i0, direction, struct_sl, "First candle direction")

    if strategy == "First_Engulfing":
        for i in range(i0 + 1, end_i):
            direction = candle_engulfing(df.iloc[i-1], df.iloc[i])
            if direction:
                struct_sl = df.iloc[i].low if direction == "LONG" else df.iloc[i].high
                return candidate_from_signal(df, i, direction, struct_sl, "First engulfing")
        return None

    if strategy.startswith("ORB_"):
        n = orb_minutes
        if i0 + n >= len(df): return None
        opening = df.iloc[i0:i0+n]
        range_high, range_low = opening.high.max(), opening.low.min()
        search_from = i0 + n
        for i in range(search_from, end_i):
            c = df.iloc[i]
            if c.close > range_high:
                return candidate_from_signal(df, i, "LONG", range_low, f"ORB {n}m close breakout")
            if c.close < range_low:
                return candidate_from_signal(df, i, "SHORT", range_high, f"ORB {n}m close breakout")
        return None

    if strategy == "Liquidity_Sweep_Engulfing":
        pre_start = start - pd.Timedelta(minutes=30)
        pre_i = idx_at_or_after(df, pre_start)
        if pre_i >= i0 or df.iloc[pre_i].timestamp != pre_start:
            return None
        pre = df.iloc[pre_i:i0]
        if len(pre) != 30: return None
        ref_high, ref_low = pre.high.max(), pre.low.min()
        sweep_side = None
        sweep_extreme = None
        for i in range(i0, end_i):
            c = df.iloc[i]
            # Detect sweep and reclaim on the same closed candle.
            if sweep_side is None:
                if c.low < ref_low and c.close > ref_low:
                    sweep_side, sweep_extreme = "LONG", c.low
                elif c.high > ref_high and c.close < ref_high:
                    sweep_side, sweep_extreme = "SHORT", c.high
                continue
            # Keep updating the extreme until a confirming engulfing appears.
            if sweep_side == "LONG":
                sweep_extreme = min(sweep_extreme, c.low)
                direction = candle_engulfing(df.iloc[i-1], c)
                if direction == "LONG":
                    return candidate_from_signal(df, i, "LONG", sweep_extreme, "Low sweep + bullish engulfing")
            else:
                sweep_extreme = max(sweep_extreme, c.high)
                direction = candle_engulfing(df.iloc[i-1], c)
                if direction == "SHORT":
                    return candidate_from_signal(df, i, "SHORT", sweep_extreme, "High sweep + bearish engulfing")
        return None
    return None


def candidate_from_signal(df, signal_i, direction, structural_sl, reason):
    entry_i = signal_i + 1
    if entry_i >= len(df): return None
    entry_open = float(df.iloc[entry_i].open)
    dist = abs(entry_open - float(structural_sl))
    if not np.isfinite(dist) or dist <= 0: return None
    # Adverse entry slippage; final SL buffer is 1% of structural distance.
    entry = entry_open * (1 + SLIPPAGE if direction == "LONG" else 1 - SLIPPAGE)
    raw_dist = abs(entry - float(structural_sl))
    final_dist = raw_dist * (1 + STOP_BUFFER)
    sl = entry - final_dist if direction == "LONG" else entry + final_dist
    return {
        "signal_i": signal_i, "entry_i": entry_i, "entry_time": df.iloc[entry_i].timestamp,
        "direction": direction, "entry": entry, "structural_sl": float(structural_sl),
        "sl": sl, "stop_distance": final_dist, "reason": reason,
    }


def simulate_trade(df, candidate, rr, equity):
    entry_i = candidate["entry_i"]
    direction = candidate["direction"]
    entry = candidate["entry"]
    sl = candidate["sl"]
    dist = candidate["stop_distance"]
    tp = entry + dist*rr if direction == "LONG" else entry - dist*rr
    risk_cash = equity * RISK_PCT
    qty = risk_cash / dist
    notional = qty * entry
    margin = notional / LEVERAGE
    if margin > equity:
        return None, "insufficient_margin"
    sign = 1 if direction == "LONG" else -1
    exit_price = None
    exit_i = None
    exit_reason = None
    # Only candles after entry are evaluated; no look-ahead into signal candle.
    for j in range(entry_i, len(df)):
        bar = df.iloc[j]
        hit_sl = (bar.low <= sl) if direction == "LONG" else (bar.high >= sl)
        hit_tp = (bar.high >= tp) if direction == "LONG" else (bar.low <= tp)
        if hit_sl and hit_tp:
            exit_price, exit_i, exit_reason = sl, j, "SL_and_TP_same_candle_assume_SL"
            break
        if hit_sl:
            exit_price, exit_i, exit_reason = sl, j, "SL"
            break
        if hit_tp:
            exit_price, exit_i, exit_reason = tp, j, "TP"
            break
    if exit_i is None:
        return {
            **candidate, "rr": rr, "equity_before": equity, "risk_cash": risk_cash,
            "qty": qty, "notional": notional, "margin": margin, "tp": tp,
            "exit_time": None, "exit_price": None, "gross_pnl": None,
            "fees": None, "net_pnl": None, "result": "OPEN", "r_multiple": None,
            "exit_reason": "OPEN_AT_END_OF_DATA", "duration_min": None,
        }, None

    # Adverse exit slippage: sell lower for long; buy higher for short.
    raw_exit = float(exit_price)
    actual_exit = raw_exit * (1 - SLIPPAGE if direction == "LONG" else 1 + SLIPPAGE)
    gross = sign * (actual_exit - entry) * qty
    fees = (entry * qty + actual_exit * qty) * TAKER_FEE
    net = gross - fees
    r_mult = net / risk_cash if risk_cash else 0
    result = "WIN" if net > 0 else "LOSS"
    duration = (df.iloc[exit_i].timestamp - candidate["entry_time"]).total_seconds()/60
    return {
        **candidate, "rr": rr, "equity_before": equity, "risk_cash": risk_cash,
        "qty": qty, "notional": notional, "margin": margin, "tp": tp,
        "exit_time": df.iloc[exit_i].timestamp, "exit_price": actual_exit,
        "gross_pnl": gross, "fees": fees, "funding": 0.0, "net_pnl": net,
        "result": result, "r_multiple": r_mult, "exit_reason": exit_reason,
        "duration_min": duration,
    }, None


def run_test(df, sessions, strategy, rr, orb_minutes=5):
    trades, skipped = [], []
    equity = INITIAL_EQUITY
    last_exit_time = None
    for s in sessions:
        candidate = get_candidate(df, s, strategy, orb_minutes)
        if not candidate: continue
        if last_exit_time is not None and candidate["entry_time"] <= last_exit_time:
            skipped.append({"session":s["session"],"entry_time":candidate["entry_time"],"reason":"previous_position_still_open"})
            continue
        trade, reason = simulate_trade(df, candidate, rr, equity)
        if reason:
            skipped.append({"session":s["session"],"entry_time":candidate["entry_time"],"reason":reason})
            continue
        trade["session"] = s["session"]
        trade["strategy"] = strategy
        trade["date_local"] = candidate["entry_time"].tz_convert(LONDON if s["session"]=="London" else NEW_YORK).date().isoformat()
        trade["entry_time_local"] = candidate["entry_time"].tz_convert(LONDON if s["session"]=="London" else NEW_YORK).isoformat()
        trade["entry_time_utc"] = candidate["entry_time"].isoformat()
        if trade["result"] != "OPEN":
            equity += trade["net_pnl"]
            last_exit_time = trade["exit_time"]
        else:
            last_exit_time = pd.Timestamp.max.tz_localize("UTC")
        trades.append(trade)
    return trades, skipped


def summarize(trades):
    closed = [t for t in trades if t["result"] in ("WIN","LOSS")]
    if not closed:
        return {"trades":len(trades),"closed_trades":0,"open_trades":len(trades),"win_rate_pct":None,
                "profit_factor":None,"net_profit_usd":0,"expectancy_r":None,"average_r":None,
                "max_drawdown_usd":0,"max_drawdown_pct":0,"total_fees_usd":0}
    pnls = np.array([t["net_pnl"] for t in closed], dtype=float)
    wins = pnls[pnls > 0]; losses = pnls[pnls < 0]
    pf = float(wins.sum()/abs(losses.sum())) if len(losses) and abs(losses.sum()) else (None if not len(wins) else float("inf"))
    eq = [INITIAL_EQUITY]
    for t in closed: eq.append(eq[-1] + t["net_pnl"])
    peaks = np.maximum.accumulate(eq)
    dd = np.array(eq)-peaks
    dd_pct = np.divide(dd, peaks, out=np.zeros_like(dd), where=peaks!=0)*100
    return {
        "trades":len(trades),"closed_trades":len(closed),"open_trades":len(trades)-len(closed),
        "wins":int((pnls>0).sum()),"losses":int((pnls<=0).sum()),
        "win_rate_pct":round(float((pnls>0).mean()*100),2),
        "profit_factor":round(pf,4) if pf is not None and math.isfinite(pf) else ("INF" if pf else None),
        "net_profit_usd":round(float(pnls.sum()),4),
        "net_return_pct":round(float((eq[-1]/INITIAL_EQUITY-1)*100),3),
        "expectancy_r":round(float(np.mean([t["r_multiple"] for t in closed])),4),
        "average_r":round(float(np.mean([t["r_multiple"] for t in closed])),4),
        "average_win_usd":round(float(wins.mean()),4) if len(wins) else 0,
        "average_loss_usd":round(float(losses.mean()),4) if len(losses) else 0,
        "largest_win_usd":round(float(wins.max()),4) if len(wins) else 0,
        "largest_loss_usd":round(float(losses.min()),4) if len(losses) else 0,
        "max_drawdown_usd":round(float(abs(dd.min())),4),
        "max_drawdown_pct":round(float(abs(dd_pct.min())),3),
        "total_fees_usd":round(float(sum(t.get("fees") or 0 for t in closed)),4),
        "avg_duration_min":round(float(np.mean([t["duration_min"] for t in closed])),2),
        "long_trades":sum(t["direction"]=="LONG" for t in closed),
        "short_trades":sum(t["direction"]=="SHORT" for t in closed),
        "max_consecutive_wins":max_streak([t["net_pnl"]>0 for t in closed], True),
        "max_consecutive_losses":max_streak([t["net_pnl"]<=0 for t in closed], False),
    }


def max_streak(values, target):
    best = cur = 0
    for v in values:
        cur = cur+1 if v == target else 0
        best = max(best,cur)
    return best


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default=START_DATE)
    parser.add_argument("--end", default=END_DATE, help="Exclusive end date, UTC")
    args = parser.parse_args()
    start = pd.Timestamp(args.start, tz="UTC")
    end = pd.Timestamp(args.end, tz="UTC")
    if end <= start: raise ValueError("END_DATE must be after START_DATE")
    print(f"Downloading {SYMBOL} {INTERVAL} from {start} to {end} ...")
    df = fetch_klines(start, end)
    quality = validate_data(df, start, end)
    df.to_csv(OUT/"xt_btcusdt_1m.csv", index=False)
    print("Data quality:", json.dumps(quality, indent=2))

    sessions = make_sessions(df)
    tests = []
    all_trades = []
    skipped_all = []
    strategies = [
        ("First_Engulfing", 5),
        ("First_Candle_Direction", 5),
        ("ORB_5m", 5),
        ("ORB_15m", 15),
        ("ORB_30m", 30),
        ("Liquidity_Sweep_Engulfing", 5),
    ]
    for strategy, orb_n in strategies:
        for session_name in ["London","New_York"]:
            selected = [s for s in sessions if s["session"] == session_name]
            for rr in [2,3]:
                trades, skipped = run_test(df, selected, strategy, rr, orb_n)
                for t in trades:
                    t["test_id"] = f"{strategy}_{session_name}_RR{rr}"
                all_trades.extend(trades)
                skipped_all.extend([{**x,"strategy":strategy,"session":session_name,"rr":rr} for x in skipped])
                summary = summarize(trades)
                tests.append({"strategy":strategy,"session":session_name,"rr":rr,**summary})

    trades_df = pd.DataFrame(all_trades)
    if not trades_df.empty:
        # Keep all fields, serialize timestamps as ISO strings.
        trades_df.to_csv(OUT/"all_trades.csv", index=False)
    summary_df = pd.DataFrame(tests)
    summary_df.to_csv(OUT/"summary.csv", index=False)
    (OUT/"summary.json").write_text(json.dumps(tests, indent=2, default=str), encoding="utf-8")
    pd.DataFrame(skipped_all).to_csv(OUT/"skipped_trades.csv", index=False)

    # Equity curve per independent test
    for test_id, group in trades_df.groupby("test_id") if not trades_df.empty else []:
        closed = group[group.result.isin(["WIN","LOSS"])].sort_values("exit_time")
        if closed.empty: continue
        equity = [INITIAL_EQUITY]
        for pnl in closed.net_pnl: equity.append(equity[-1]+float(pnl))
        plt.figure(figsize=(10,4))
        plt.plot(range(len(equity)), equity)
        plt.title(test_id + " Equity Curve")
        plt.xlabel("Closed trade number")
        plt.ylabel("Equity (USD)")
        plt.grid(True, alpha=.25)
        plt.tight_layout()
        safe = test_id.replace("/","_")
        plt.savefig(OUT/f"equity_{safe}.png", dpi=140)
        plt.close()

    config = {
        "symbol":SYMBOL,"interval":INTERVAL,"start":str(start),"end_exclusive":str(end),
        "initial_equity":INITIAL_EQUITY,"risk_pct":RISK_PCT,"leverage":LEVERAGE,
        "taker_fee_per_side":TAKER_FEE,"slippage_per_side":SLIPPAGE,
        "stop_buffer_of_structural_distance":STOP_BUFFER,"window_minutes":WINDOW_MINUTES,
        "sessions":{"London":"08:00 Europe/London","New_York":"09:30 America/New_York"},
        "funding":"NOT INCLUDED; intraday trades may cross funding timestamps. Review this limitation.",
        "execution":"Entry at next candle open; adverse slippage; conservative SL if SL and TP touched in same candle.",
        "note":"Each strategy/session/RR is an independent equity simulation. Maximum one position at a time within each test."
    }
    (OUT/"config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    with open(OUT/"REPORT.md","w",encoding="utf-8") as f:
        f.write("# XT BTCUSDT 1m Backtest Report\n\n")
        f.write("## Configuration\n\n")
        f.write("```json\n"+json.dumps(config,indent=2)+"\n```\n\n")
        f.write("## Data quality\n\n```json\n"+json.dumps(quality,indent=2)+"\n```\n\n")
        f.write("## Results\n\n")
        f.write(summary_df.to_markdown(index=False) if not summary_df.empty else "No results")
        f.write("\n\n## Important limitations\n- Funding fees are not included.\n- Taker fee and slippage are configurable model assumptions, not a verified personal XT fee tier.\n- Intrabar ordering is unknown when SL and TP are both touched; SL is assumed first.\n- ORB versions 5/15/30 minutes are all reported separately.\n")
    print("\nBACKTEST COMPLETE")
    print(summary_df.to_string(index=False))
    print(f"\nFiles saved in: {OUT.resolve()}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"FATAL: {e}", file=sys.stderr)
        raise