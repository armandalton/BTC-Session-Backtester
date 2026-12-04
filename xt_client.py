import time
import requests
import pandas as pd

from datetime import datetime, timedelta, timezone

from config import (
    BASE_URL,
    SYMBOL,
    INTERVAL,
    MONTHS_BACK,
    WARMUP_DAYS,
)


ENDPOINT = (
    BASE_URL
    + "/future/market/v1/public/q/kline"
)

LIMIT = 1500

SESSION = requests.Session()


def get_date_range():

    end = datetime.now(timezone.utc)

    # Six calendar months, not an approximate 180 days
    start = end - pd.DateOffset(months=MONTHS_BACK)

    warmup_start = (
        start - timedelta(days=WARMUP_DAYS)
    )

    return warmup_start, start, end


def request_page(start_ms, end_ms):

    params = {
        "symbol": SYMBOL,
        "interval": INTERVAL,
        "startTime": start_ms,
        "endTime": end_ms,
        "limit": LIMIT,
    }

    for attempt in range(6):

        try:

            response = SESSION.get(
                ENDPOINT,
                params=params,
                timeout=30,
            )

            if response.status_code == 429:
                time.sleep(2 ** attempt)
                continue

            response.raise_for_status()

            payload = response.json()

            if payload.get("returnCode") not in (0, None):
                raise RuntimeError(
                    f"XT API error: {payload}"
                )

            if payload.get("error", {}).get("code"):
                raise RuntimeError(
                    f"XT API error: {payload}"
                )

            rows = payload.get("result", [])

            if isinstance(rows, dict):
                rows = rows.get("result", [])

            return rows

        except requests.RequestException:

            if attempt == 5:
                raise

            time.sleep(2 ** attempt)

    return []


def parse_candle(candle):

    if isinstance(candle, dict):

        return {
            "timestamp": int(candle["t"]),
            "open": float(candle["o"]),
            "high": float(candle["h"]),
            "low": float(candle["l"]),
            "close": float(candle["c"]),
            "volume": float(candle.get("a", 0)),
        }

    # Also supports array-style candle responses
    return {
        "timestamp": int(candle[0]),
        "open": float(candle[1]),
        "high": float(candle[2]),
        "low": float(candle[3]),
        "close": float(candle[4]),
        "volume": float(candle[5]),
    }


def download_data():

    warmup_start, start, end = get_date_range()

    start_ms = int(warmup_start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)

    all_candles = []

    cursor = start_ms

    print("Downloading XT BTC_USDT 1m data...")
    print("Start:", warmup_start)
    print("End:", end)

    while cursor < end_ms:

        rows = request_page(
            cursor,
            end_ms,
        )

        if not rows:
            break

        parsed = [
            parse_candle(row)
            for row in rows
        ]

        parsed.sort(
            key=lambda x: x["timestamp"]
        )

        all_candles.extend(parsed)

        last_timestamp = parsed[-1]["timestamp"]

        next_cursor = last_timestamp + 60000

        if next_cursor <= cursor:
            raise RuntimeError(
                "Pagination did not advance."
            )

        cursor = next_cursor

        print(
            f"Downloaded: {len(all_candles):,} candles",
            end="\r",
        )

        time.sleep(0.05)

    if not all_candles:
        raise RuntimeError(
            "No historical data received from XT."
        )

    df = pd.DataFrame(all_candles)

    df = df.drop_duplicates(
        subset=["timestamp"]
    )

    df["datetime"] = pd.to_datetime(
        df["timestamp"],
        unit="ms",
        utc=True,
    )

    df = df.set_index("datetime")

    df = df.sort_index()

    df = df[
        ["open", "high", "low", "close", "volume"]
    ]

    df = df[
        ~df.index.duplicated(keep="last")
    ]

    # EMA must have historical warmup candles
    df["ema20"] = df["close"].ewm(
        span=20,
        adjust=False,
        min_periods=20,
    ).mean()

    # Exact backtest period
    df = df[
        (df.index >= start)
        & (df.index < end)
    ]

    df.to_csv(
        "output/market_data.csv"
    )

    expected = int(
        (end - start).total_seconds() / 60
    )

    actual = len(df)

    print("\nDownload completed.")
    print("Expected candles:", expected)
    print("Received candles:", actual)
    print(
        "Coverage:",
        round(actual / expected * 100, 4),
        "%"
    )

    missing = expected - actual

    print("Missing candles:", missing)

    return df