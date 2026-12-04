
import os
import numpy as np
import pandas as pd

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from config import (
    SESSIONS,
    STOP_LOSSES,
    RISK_REWARDS,
    FEE_PER_SIDE,
    SLIPPAGE_PER_SIDE,
    INCLUDE_WEEKENDS,
    STOP_FIRST_IF_BOTH_HIT,
    OUTPUT_DIR,
    SYMBOL,
    EMA_PERIOD,
    FAIL_ON_MISSING_CANDLES,
)

from xt_client import download_data


# ==========================================
# SESSION TIMESTAMPS
# ==========================================

def make_timestamp(day, clock, timezone_name):

    hour, minute = map(
        int,
        clock.split(":")
    )

    local_dt = datetime(
        day.year,
        day.month,
        day.day,
        hour,
        minute,
        tzinfo=ZoneInfo(timezone_name),
    )

    return pd.Timestamp(
        local_dt.astimezone(
            ZoneInfo("UTC")
        )
    )


def get_sessions(df):

    sessions = []

    first_day = df.index.min().date()
    last_day = df.index.max().date()

    current_day = first_day

    while current_day <= last_day:

        if (
            INCLUDE_WEEKENDS
            or current_day.weekday() < 5
        ):

            for name, settings in SESSIONS.items():

                session_start = make_timestamp(
                    current_day,
                    settings["start"],
                    settings["timezone"],
                )

                session_end = make_timestamp(
                    current_day,
                    settings["end"],
                    settings["timezone"],
                )

                sessions.append({

                    "session": name,

                    "date": str(current_day),

                    "start": session_start,

                    "end": session_end,

                    "timezone": settings["timezone"],

                })

        current_day += timedelta(days=1)

    return sessions


# ==========================================
# SIGNAL GENERATION
# ==========================================

def get_signal(df, session):

    start = session["start"]

    if start not in df.index:
        return None

    candle = df.loc[start]

    if pd.isna(candle["ema20"]):
        return None

    if candle["close"] > candle["ema20"]:

        direction = "BUY"

    elif candle["close"] < candle["ema20"]:

        direction = "SELL"

    else:

        return None

    # Entry on the next candle open
    entry_time = start + pd.Timedelta(minutes=1)

    if entry_time not in df.index:
        return None

    entry_candle = df.loc[entry_time]

    return {

        "date": session["date"],

        "session": session["session"],

        "timezone": session["timezone"],

        "signal_time": start,

        "entry_time": entry_time,

        "session_end": session["end"],

        "direction": direction,

        "signal_open": float(candle["open"]),

        "signal_high": float(candle["high"]),

        "signal_low": float(candle["low"]),

        "signal_close": float(candle["close"]),

        "ema20": float(candle["ema20"]),

        "entry_price": float(entry_candle["open"]),

    }


# ==========================================
# PNL CALCULATION
# ==========================================

def calculate_pnl(
    direction,
    entry_price,
    exit_price,
):

    if direction == "BUY":

        entry_fill = (
            entry_price
            * (1 + SLIPPAGE_PER_SIDE)
        )

        exit_fill = (
            exit_price
            * (1 - SLIPPAGE_PER_SIDE)
        )

        gross = (
            exit_fill - entry_fill
        ) / entry_fill

    else:

        entry_fill = (
            entry_price
            * (1 - SLIPPAGE_PER_SIDE)
        )

        exit_fill = (
            exit_price
            * (1 + SLIPPAGE_PER_SIDE)
        )

        gross = (
            entry_fill - exit_fill
        ) / entry_fill

    entry_fee = FEE_PER_SIDE

    exit_fee = (
        FEE_PER_SIDE
        * exit_fill / entry_fill
    )

    total_fees = entry_fee + exit_fee

    net = gross - total_fees

    return {

        "gross_pct": gross * 100,

        "fee_pct": total_fees * 100,

        "net_pct": net * 100,

        "entry_fill": entry_fill,

        "exit_fill": exit_fill,

    }


# ==========================================
# TRADE SIMULATION
# ==========================================

def simulate_trade(
    df,
    signal,
    stop_loss=None,
    rr=None,
):

    direction = signal["direction"]

    entry = signal["entry_price"]

    if entry <= 0:
        return None

    # Calculate stop and target
    if stop_loss is not None:

        if direction == "BUY":

            stop_price = (
                entry * (1 - stop_loss)
            )

            target_price = (
                entry * (1 + stop_loss * rr)
            )

        else:

            stop_price = (
                entry * (1 + stop_loss)
            )

            target_price = (
                entry * (1 - stop_loss * rr)
            )

    else:

        stop_price = None
        target_price = None

    # Candles from entry until session end
    candles = df.loc[
        (df.index >= signal["entry_time"])
        & (df.index < signal["session_end"])
    ]

    if candles.empty:
        return None

    exit_price = None
    exit_time = None
    exit_reason = None

    # ======================================
    # WALK FORWARD THROUGH EVERY CANDLE
    # ======================================

    if stop_loss is not None:

        for candle_time, candle in candles.iterrows():

            candle_open = float(candle["open"])
            candle_high = float(candle["high"])
            candle_low = float(candle["low"])

            if direction == "BUY":

                stop_hit = (
                    candle_low <= stop_price
                )

                target_hit = (
                    candle_high >= target_price
                )

            else:

                stop_hit = (
                    candle_high >= stop_price
                )

                target_hit = (
                    candle_low <= target_price
                )

            # Both levels touched in the same candle
            if stop_hit and target_hit:

                if STOP_FIRST_IF_BOTH_HIT:

                    # Stop gap protection
                    if direction == "BUY":
                        exit_price = min(
                            stop_price,
                            candle_open
                        )
                    else:
                        exit_price = max(
                            stop_price,
                            candle_open
                        )

                    exit_reason = "STOP_BOTH_HIT"

                else:

                    exit_price = target_price

                    exit_reason = "TARGET_BOTH_HIT"

                exit_time = (
                    candle_time
                    + pd.Timedelta(minutes=1)
                )

                break

            # Stop loss
            if stop_hit:

                if direction == "BUY":

                    exit_price = min(
                        stop_price,
                        candle_open
                    )

                else:

                    exit_price = max(
                        stop_price,
                        candle_open
                    )

                exit_reason = "STOP"

                exit_time = (
                    candle_time
                    + pd.Timedelta(minutes=1)
                )

                break

            # Take profit
            if target_hit:

                exit_price = target_price

                exit_reason = "TARGET"

                exit_time = (
                    candle_time
                    + pd.Timedelta(minutes=1)
                )

                break

    # ======================================
    # SESSION END EXIT
    # ======================================

    if exit_price is None:

        last_candle = candles.iloc[-1]

        last_time = candles.index[-1]

        exit_price = float(
            last_candle["close"]
        )

        exit_time = (
            last_time
            + pd.Timedelta(minutes=1)
        )

        exit_reason = "SESSION_END"

    # ======================================
    # PNL
    # ======================================

    pnl = calculate_pnl(
        direction,
        entry,
        exit_price,
    )

    hold_minutes = (
        exit_time - signal["entry_time"]
    ).total_seconds() / 60

    return {

        "date": signal["date"],

        "session": signal["session"],

        "direction": direction,

        "signal_time": signal["signal_time"],

        "entry_time": signal["entry_time"],

        "exit_time": exit_time,

        "session_end": signal["session_end"],

        "entry_price": entry,

        "entry_fill": pnl["entry_fill"],

        "exit_price": exit_price,

        "exit_fill": pnl["exit_fill"],

        "stop_loss_pct": (
            stop_loss * 100
            if stop_loss is not None
            else None
        ),

        "risk_reward": rr,

        "stop_price": stop_price,

        "target_price": target_price,

        "exit_reason": exit_reason,

        "gross_pct": pnl["gross_pct"],

        "fee_pct": pnl["fee_pct"],

        "net_pct": pnl["net_pct"],

        "hold_minutes": hold_minutes,

        "symbol": SYMBOL,

        "ema_period": EMA_PERIOD,

        "config": (
            f"SL_{stop_loss * 100:.1f}_RR_{rr}"
            if stop_loss is not None
            else "SESSION_END_ONLY"
        ),

    }


# ==========================================
# BUILD ALL CONFIGURATIONS
# ==========================================

def build_all_results(df):

    all_sessions = get_sessions(df)

    signals = []

    missing_starts = []

    print("\n================================")
    print("SIGNAL GENERATION")
    print("================================")

    for session in all_sessions:

        signal = get_signal(
            df,
            session,
        )

        if signal is not None:

            signals.append(signal)

        elif session["start"] in df.index:

            missing_starts.append({
                "date": session["date"],
                "session": session["session"],
                "reason": "EMA unavailable or equal to close",
            })

        else:

            missing_starts.append({
                "date": session["date"],
                "session": session["session"],
                "reason": "Session start candle missing",
            })

    if not signals:

        raise RuntimeError(
            "No valid trading signals found."
        )

    signals_df = pd.DataFrame(signals)

    signals_df.to_csv(
        f"{OUTPUT_DIR}/signals.csv",
        index=False,
    )

    pd.DataFrame(
        missing_starts
    ).to_csv(
        f"{OUTPUT_DIR}/missing_session_signals.csv",
        index=False,
    )

    print("Sessions checked:", len(all_sessions))
    print("Valid signals:", len(signals))
    print("Missing/invalid signals:", len(missing_starts))

    all_results = []

    total_configs = (
        len(STOP_LOSSES)
        * len(RISK_REWARDS)
        + 1
    )

    config_number = 0

    # ======================================
    # ALL STOP / RR COMBINATIONS
    # ======================================

    for stop in STOP_LOSSES:

        for rr in RISK_REWARDS:

            config_number += 1

            config_name = (
                f"SL_{stop * 100:.1f}_RR_{rr}"
            )

            print(
                f"\n[{config_number}/{total_configs}] "
                f"Testing {config_name}"
            )

            for signal in signals:

                result = simulate_trade(
                    df,
                    signal,
                    stop_loss=stop,
                    rr=rr,
                )

                if result is not None:
                    all_results.append(result)

    # ======================================
    # SESSION END ONLY
    # ======================================

    config_number += 1

    print(
        f"\n[{config_number}/{total_configs}] "
        "Testing SESSION_END_ONLY"
    )

    for signal in signals:

        result = simulate_trade(
            df,
            signal,
            stop_loss=None,
            rr=None,
        )

        if result is not None:
            all_results.append(result)

    if not all_results:

        raise RuntimeError(
            "No backtest results generated."
        )

    results_df = pd.DataFrame(
        all_results
    )

    results_df = results_df.sort_values(
        ["exit_time", "entry_time"]
    ).reset_index(drop=True)

    results_df.to_csv(
        f"{OUTPUT_DIR}/all_trades.csv",
        index=False,
    )

    return results_df


# ==========================================
# PERFORMANCE METRICS
# ==========================================

def calculate_metrics(group):

    group = group.sort_values(
        ["exit_time", "entry_time"]
    )

    pnl = group["net_pct"]

    wins = pnl[pnl > 0]

    losses = pnl[pnl < 0]

    gross_profit = wins.sum()

    gross_loss = abs(losses.sum())

    if gross_loss > 0:

        profit_factor = (
            gross_profit / gross_loss
        )

    elif gross_profit > 0:

        profit_factor = float("inf")

    else:

        profit_factor = 0

    # Sequential trade-level equity curve.
    # This assumes full-equity reinvestment per trade.
    equity = (
        1 + pnl / 100
    ).cumprod()

    drawdown = (
        equity / equity.cummax() - 1
    ) * 100

    compounded_return = (
        equity.iloc[-1] - 1
    ) * 100

    return {

        "total_trades": len(group),

        "wins": len(wins),

        "losses": len(losses),

        "breakeven": (pnl == 0).sum(),

        "win_rate_pct": (
            len(wins) / len(group) * 100
        ),

        "total_net_pct": pnl.sum(),

        "compounded_return_pct": compounded_return,

        "average_net_pct": pnl.mean(),

        "median_net_pct": pnl.median(),

        "best_trade_pct": pnl.max(),

        "worst_trade_pct": pnl.min(),

        "profit_factor": profit_factor,

        "max_drawdown_pct": drawdown.min(),

        "average_hold_minutes": (
            group["hold_minutes"].mean()
        ),

        "total_fees_pct": group["fee_pct"].sum(),

        "stop_exits": (
            group["exit_reason"]
            .isin(["STOP", "STOP_BOTH_HIT"])
            .sum()
        ),

        "target_exits": (
            group["exit_reason"]
            .isin(["TARGET", "TARGET_BOTH_HIT"])
            .sum()
        ),

        "session_end_exits": (
            group["exit_reason"] == "SESSION_END"
        ).sum(),

        "average_winner_pct": (
            wins.mean() if len(wins) else 0
        ),

        "average_loser_pct": (
            losses.mean() if len(losses) else 0
        ),

    }


# ==========================================
# MAIN SUMMARY
# ==========================================

def create_summary(results):

    rows = []

    for config, group in results.groupby("config"):

        metrics = calculate_metrics(group)

        metrics["config"] = config

        rows.append(metrics)

    summary = pd.DataFrame(rows)

    summary = summary.sort_values(
        "compounded_return_pct",
        ascending=False,
    )

    summary.to_csv(
        f"{OUTPUT_DIR}/summary.csv",
        index=False,
    )

    return summary


# ==========================================
# SESSION SUMMARY
# ==========================================

def create_session_summary(results):

    rows = []

    for (config, session), group in results.groupby(
        ["config", "session"]
    ):

        metrics = calculate_metrics(group)

        metrics["config"] = config

        metrics["session"] = session

        rows.append(metrics)

    output = pd.DataFrame(rows)

    output = output.sort_values(
        ["session", "compounded_return_pct"],
        ascending=[True, False],
    )

    output.to_csv(
        f"{OUTPUT_DIR}/session_summary.csv",
        index=False,
    )

    return output


# ==========================================
# DIRECTION SUMMARY
# ==========================================

def create_direction_summary(results):

    rows = []

    for (
        config,
        session,
        direction
    ), group in results.groupby(
        ["config", "session", "direction"]
    ):

        metrics = calculate_metrics(group)

        metrics["config"] = config

        metrics["session"] = session

        metrics["direction"] = direction

        rows.append(metrics)

    output = pd.DataFrame(rows)

    output.to_csv(
        f"{OUTPUT_DIR}/direction_summary.csv",
        index=False,
    )

    return output


# ==========================================
# MONTHLY SUMMARY
# ==========================================

def create_monthly_summary(results):

    data = results.copy()

    data["month"] = pd.to_datetime(
        data["entry_time"],
        utc=True,
    ).dt.strftime("%Y-%m")

    rows = []

    for (config, month), group in data.groupby(
        ["config", "month"]
    ):

        metrics = calculate_metrics(group)

        metrics["config"] = config

        metrics["month"] = month

        rows.append(metrics)

    output = pd.DataFrame(rows)

    output.to_csv(
        f"{OUTPUT_DIR}/monthly_summary.csv",
        index=False,
    )

    return output


# ==========================================
# MAIN
# ==========================================

def main():

    os.makedirs(
        OUTPUT_DIR,
        exist_ok=True,
    )

    print("\n================================")
    print("BTC SESSION EMA20 BACKTEST")
    print("================================")

    print("Symbol:", SYMBOL)
    print("EMA:", EMA_PERIOD)
    print("Stop losses:", STOP_LOSSES)
    print("Risk rewards:", RISK_REWARDS)

    # Download XT data
    df = download_data()

    if df.empty:

        raise RuntimeError(
            "Empty market dataframe."
        )

    if FAIL_ON_MISSING_CANDLES:

        quality = pd.read_csv(
            f"{OUTPUT_DIR}/data_quality.csv"
        )

        if int(quality.iloc[0]["missing_candles"]) > 0:

            raise RuntimeError(
                "Data quality validation failed."
            )

    print("\n================================")
    print("BACKTEST START")
    print("================================")

    print("Candles:", len(df))

    results = build_all_results(df)

    print("\nCreating reports...")

    summary = create_summary(results)

    session_summary = create_session_summary(
        results
    )

    direction_summary = create_direction_summary(
        results
    )

    monthly_summary = create_monthly_summary(
        results
    )

    print("\n================================")
    print("OVERALL RESULTS")
    print("================================")

    print(
        summary.to_string(index=False)
    )

    print("\n================================")
    print("SESSION RESULTS")
    print("================================")

    print(
        session_summary.to_string(index=False)
    )

    print("\n================================")
    print("DIRECTION RESULTS")
    print("================================")

    print(
        direction_summary.to_string(index=False)
    )

    print("\n================================")
    print("MONTHLY RESULTS")
    print("================================")

    print(
        monthly_summary.to_string(index=False)
    )

    print("\n================================")
    print("BACKTEST COMPLETED")
    print("================================")

    print("Total trades:", len(results))

    print("Configurations:", results["config"].nunique())

    print("Output directory:", OUTPUT_DIR)

    print("\nGenerated files:")

    for filename in sorted(os.listdir(OUTPUT_DIR)):

        print(" -", filename)


if __name__ == "__main__":

    main()
