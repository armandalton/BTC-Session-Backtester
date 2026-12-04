import os
import pandas as pd

from datetime import datetime, time, timedelta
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
)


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

            for session_name, settings in SESSIONS.items():

                start = make_timestamp(
                    current_day,
                    settings["start"],
                    settings["timezone"],
                )

                end = make_timestamp(
                    current_day,
                    settings["end"],
                    settings["timezone"],
                )

                sessions.append({
                    "session": session_name,
                    "date": str(current_day),
                    "start": start,
                    "end": end,
                })

        current_day += timedelta(days=1)

    return sessions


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

    entry_time = start + pd.Timedelta(minutes=1)

    if entry_time not in df.index:
        return None

    entry_candle = df.loc[entry_time]

    return {
        **session,
        "signal_time": start,
        "entry_time": entry_time,
        "direction": direction,
        "signal_open": candle["open"],
        "signal_close": candle["close"],
        "ema20": candle["ema20"],
        "entry_price": entry_candle["open"],
    }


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

    fees = FEE_PER_SIDE * (
        1 + exit_fill / entry_fill
    )

    net = gross - fees

    return {
        "gross_pct": gross * 100,
        "fee_pct": fees * 100,
        "net_pct": net * 100,
    }


def simulate_trade(
    df,
    signal,
    stop_loss=None,
    rr=None,
):

    direction = signal["direction"]

    entry = signal["entry_price"]

    if direction == "BUY":
        stop_price = (
            entry * (1 - stop_loss)
            if stop_loss is not None
            else None
        )

        target_price = (
            entry * (1 + stop_loss * rr)
            if stop_loss is not None
            else None
        )

    else:
        stop_price = (
            entry * (1 + stop_loss)
            if stop_loss is not None
            else None
        )

        target_price = (
            entry * (1 - stop_loss * rr)
            if stop_loss is not None
            else None
        )

    candles = df.loc[
        (df.index >= signal["entry_time"])
        & (df.index < signal["end"])
    ]

    if candles.empty:
        return None

    exit_price = None
    exit_time = None
    exit_reason = None

    for candle_time, candle in candles.iterrows():

        if stop_loss is not None:

            if direction == "BUY":

                stop_hit = (
                    candle["low"] <= stop_price
                )

                target_hit = (
                    candle["high"] >= target_price
                )

            else:

                stop_hit = (
                    candle["high"] >= stop_price
                )

                target_hit = (
                    candle["low"] <= target_price
                )

            if stop_hit and target_hit:

                if STOP_FIRST_IF_BOTH_HIT:

                    exit_price = stop_price
                    exit_reason = "STOP_BOTH_HIT"

                else:

                    exit_price = target_price
                    exit_reason = "TARGET_BOTH_HIT"

                exit_time = candle_time
                break

            if stop_hit:

                exit_price = stop_price
                exit_reason = "STOP"
                exit_time = candle_time
                break

            if target_hit:

                exit_price = target_price
                exit_reason = "TARGET"
                exit_time = candle_time
                break

    if exit_price is None:

        last_candle = candles.iloc[-1]

        exit_price = last_candle["close"]
        exit_time = candles.index[-1]
        exit_reason = "SESSION_END"

    pnl = calculate_pnl(
        direction,
        entry,
        exit_price,
    )

    return {
        "date": signal["date"],
        "session": signal["session"],
        "direction": direction,

        "signal_time": signal["signal_time"],
        "entry_time": signal["entry_time"],
        "exit_time": exit_time,

        "entry_price": entry,
        "exit_price": exit_price,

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

        "hold_minutes": (
            exit_time - signal["entry_time"]
        ).total_seconds() / 60,

        "symbol": SYMBOL,
        "ema_period": EMA_PERIOD,
    }


def build_all_results(df):

    signals = []

    sessions = get_sessions(df)

    print(
        "Checking session signals:",
        len(sessions)
    )

    for session in sessions:

        signal = get_signal(
            df,
            session,
        )

        if signal is not None:
            signals.append(signal)

    print(
        "Valid trades:",
        len(signals)
    )

    signal_df = pd.DataFrame(signals)

    if signal_df.empty:
        raise RuntimeError(
            "No valid signals found."
        )

    signal_df.to_csv(
        f"{OUTPUT_DIR}/signals.csv",
        index=False,
    )

    all_results = []

    total_configs = (
        len(STOP_LOSSES)
        * len(RISK_REWARDS)
        + 1
    )

    print(
        "Running configurations:",
        total_configs
    )

    # =========================
    # STOP LOSS + RR TESTS
    # =========================

    for stop in STOP_LOSSES:

        for rr in RISK_REWARDS:

            config_name = (
                f"SL_{stop * 100:.1f}_RR_{rr}"
            )

            print("Testing:", config_name)

            for signal in signals:

                result = simulate_trade(
                    df,
                    signal,
                    stop_loss=stop,
                    rr=rr,
                )

                if result:

                    result["config"] = config_name

                    all_results.append(result)

    # =========================
    # SESSION END EXIT
    # =========================

    print("Testing: SESSION_END_ONLY")

    for signal in signals:

        result = simulate_trade(
            df,
            signal,
            stop_loss=None,
            rr=None,
        )

        if result:

            result["config"] = "SESSION_END_ONLY"

            all_results.append(result)

    results_df = pd.DataFrame(
        all_results
    )

    results_df.to_csv(
        f"{OUTPUT_DIR}/all_trades.csv",
        index=False,
    )

    return results_df


def create_summary(results):

    summary = []

    for config, group in results.groupby("config"):

        pnl = group["net_pct"]

        winners = group[pnl > 0]
        losers = group[pnl < 0]

        gross_profit = winners["net_pct"].sum()

        gross_loss = abs(
            losers["net_pct"].sum()
        )

        profit_factor = (
            gross_profit / gross_loss
            if gross_loss > 0
            else float("inf")
        )

        equity = (
            1 + group["net_pct"] / 100
        ).cumprod()

        drawdown = (
            equity / equity.cummax() - 1
        ) * 100

        summary.append({

            "config": config,

            "total_trades": len(group),

            "wins": len(winners),

            "losses": len(losers),

            "win_rate_pct": (
                len(winners) / len(group) * 100
            ),

            "total_net_pct": pnl.sum(),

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

            "session_end_exits": (
                group["exit_reason"] == "SESSION_END"
            ).sum(),

        })

    summary_df = pd.DataFrame(summary)

    summary_df = summary_df.sort_values(
        "total_net_pct",
        ascending=False,
    )

    summary_df.to_csv(
        f"{OUTPUT_DIR}/summary.csv",
        index=False,
    )

    return summary_df


def create_session_summary(results):

    grouped = results.groupby(
        ["config", "session"]
    )

    rows = []

    for (config, session), group in grouped:

        pnl = group["net_pct"]

        rows.append({

            "config": config,

            "session": session,

            "trades": len(group),

            "wins": (pnl > 0).sum(),

            "losses": (pnl < 0).sum(),

            "win_rate_pct": (
                pnl.gt(0).mean() * 100
            ),

            "net_profit_pct": pnl.sum(),

            "average_profit_pct": pnl.mean(),

            "best_trade_pct": pnl.max(),

            "worst_trade_pct": pnl.min(),

        })

    output = pd.DataFrame(rows)

    output.to_csv(
        f"{OUTPUT_DIR}/session_summary.csv",
        index=False,
    )

    return output


def main():

    os.makedirs(
        OUTPUT_DIR,
        exist_ok=True,
    )

    from xt_client import download_data

    df = download_data()

    results = build_all_results(df)

    summary = create_summary(results)

    session_summary = create_session_summary(
        results
    )

    print("\n==========================")
    print("MAIN RESULTS")
    print("==========================")

    print(
        summary.to_string(index=False)
    )

    print("\n==========================")
    print("SESSION RESULTS")
    print("==========================")

    print(
        session_summary.to_string(index=False)
    )

    print("\nCompleted successfully.")

    print(
        "Results saved in:",
        OUTPUT_DIR
    )


if __name__ == "__main__":
    main()