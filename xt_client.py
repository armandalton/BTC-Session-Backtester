
import os
import time
import requests
import pandas as pd

from datetime import timedelta

from config import (
    BASE_URL,
    SYMBOL,
    INTERVAL,
    MONTHS_BACK,
    WARMUP_DAYS,
    API_LIMIT,
    OUTPUT_DIR,
)


ENDPOINT = BASE_URL + "/future/market/v1/public/q/kline"

SESSION = requests.Session()

SESSION.headers.update({
    "Accept": "application/json",
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": "BTC-Session-Backtester/1.0",
})


def get_date_range():

    end = pd.Timestamp.now(
        tz="UTC"
    ).floor("min")

    start = (
        end - pd.DateOffset(
            months=MONTHS_BACK
        )
    ).floor("min")

    warmup_start = (
        start - pd.Timedelta(
            days=WARMUP_DAYS
        )
    )

    return warmup_start, start, end


def normalize_timestamp(value):

    value = int(value)

    # Convert seconds to milliseconds if needed
    if value < 100_000_000_000:
        value *= 1000

    return value


def parse_candle(candle):

    if isinstance(candle, dict):

        required = [
            "t",
            "o",
            "h",
            "l",
            "c",
        ]

        for key in required:

            if key not in candle:
                raise ValueError(
                    f"Missing candle field: {key}"
                )

        return {
            "timestamp": normalize_timestamp(
                candle["t"]
            ),

            "open": float(candle["o"]),
            "high": float(candle["h"]),
            "low": float(candle["l"]),
            "close": float(candle["c"]),

            "volume": float(
                candle.get("a") or 0
            ),
        }

    if isinstance(candle, (list, tuple)):

        if len(candle) < 6:
            raise ValueError(
                f"Invalid candle array: {candle}"
            )

        return {
            "timestamp": normalize_timestamp(
                candle[0]
            ),

            "open": float(candle[1]),
            "high": float(candle[2]),
            "low": float(candle[3]),
            "close": float(candle[4]),
            "volume": float(candle[5]),
        }

    raise ValueError(
        f"Unknown candle structure: {candle}"
    )


def request_page(start_ms, end_ms):

    params = {
        "symbol": SYMBOL,
        "interval": INTERVAL,
        "startTime": start_ms,
        "endTime": end_ms,
        "limit": API_LIMIT,
    }

    for attempt in range(6):

        try:

            response = SESSION.get(
                ENDPOINT,
                params=params,
                timeout=45,
            )

            if response.status_code == 429:

                wait = 2 ** attempt

                print(
                    f"Rate limited. Waiting {wait}s"
                )

                time.sleep(wait)
                continue

            if response.status_code >= 500:

                if attempt == 5:
                    response.raise_for_status()

                time.sleep(2 ** attempt)
                continue

            response.raise_for_status()

            try:
                payload = response.json()

            except ValueError:

                raise RuntimeError(
                    "XT returned invalid JSON: "
                    + response.text[:1000]
                )

            if not isinstance(payload, dict):

                raise RuntimeError(
                    f"Unexpected response: {payload}"
                )

            # Important:
            # XT can return error = null

            error = payload.get("error") or {}

            if isinstance(error, dict):

                error_code = error.get("code")
                error_msg = error.get("msg")

            else:

                error_code = error
                error_msg = str(error)

            return_code = payload.get("returnCode")

            if return_code not in (None, 0, "0"):

                raise RuntimeError(
                    f"XT returnCode={return_code}, "
                    f"error={error}, response={payload}"
                )

            if error_code not in (None, "", 0, "0"):

                raise RuntimeError(
                    f"XT API error: "
                    f"{error_code} - {error_msg}"
                )

            rows = payload.get("result")

            if rows is None:

                raise RuntimeError(
                    f"XT response has no result: {payload}"
                )

            if isinstance(rows, dict):

                rows = rows.get("result")

            if not isinstance(rows, list):

                raise RuntimeError(
                    f"Unexpected candle result: {rows}"
                )

            return rows

        except requests.RequestException as exc:

            if attempt == 5:

                raise RuntimeError(
                    f"XT request failed: {exc}"
                )

            time.sleep(2 ** attempt)

    raise RuntimeError(
        "XT request failed after all retries."
    )


def download_data():

    os.makedirs(
        OUTPUT_DIR,
        exist_ok=True,
    )

    warmup_start, start, end = get_date_range()

    start_ms = int(
        warmup_start.timestamp() * 1000
    )

    end_ms = int(
        end.timestamp() * 1000
    )

    all_candles = []

    # Each request covers at most 1500 minutes.
    chunk_ms = API_LIMIT * 60_000

    cursor = start_ms

    total_chunks = (
        end_ms - start_ms + chunk_ms - 1
    ) // chunk_ms

    chunk_number = 0

    print("\n================================")
    print("XT HISTORICAL DATA DOWNLOAD")
    print("================================")

    print("Symbol:", SYMBOL)
    print("Interval:", INTERVAL)
    print("Warmup start:", warmup_start)
    print("Backtest start:", start)
    print("End:", end)
    print("Chunks:", total_chunks)

    while cursor < end_ms:

        chunk_number += 1

        chunk_end = min(
            cursor + chunk_ms - 60_000,
            end_ms - 60_000,
        )

        rows = request_page(
            cursor,
            chunk_end,
        )

        parsed = [
            parse_candle(row)
            for row in rows
        ]

        all_candles.extend(parsed)

        print(
            f"Chunk {chunk_number}/{total_chunks} | "
            f"Received: {len(parsed)} | "
            f"Total: {len(all_candles):,}"
        )

        # Move to the next non-overlapping minute
        cursor = chunk_end + 60_000

        time.sleep(0.05)

    if not all_candles:

        raise RuntimeError(
            "No historical data received from XT."
        )

    df = pd.DataFrame(all_candles)

    df = df.drop_duplicates(
        subset=["timestamp"],
        keep="last",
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

    # Remove any candle outside requested range
    df = df[
        (df.index >= warmup_start)
        & (df.index < end)
    ]

    if df.empty:

        raise RuntimeError(
            "No candles remain after date filtering."
        )

    # Check timestamp alignment
    invalid_alignment = (
        df.index.second != 0
    )

    if invalid_alignment.any():

        raise RuntimeError(
            "XT returned candles not aligned to 1-minute boundaries."
        )

    # Build expected backtest index
    expected_index = pd.date_range(
        start=start,
        end=end - pd.Timedelta(minutes=1),
        freq="1min",
        tz="UTC",
    )

    test_df = df.loc[
        (df.index >= start)
        & (df.index < end)
    ]

    missing_index = expected_index.difference(
        test_df.index
    )

    duplicate_count = (
        len(all_candles) - len(df)
    )

    # Data quality report
    quality = pd.DataFrame([{

        "symbol": SYMBOL,

        "interval": INTERVAL,

        "start": str(start),

        "end": str(end),

        "expected_candles": len(expected_index),

        "received_candles": len(test_df),

        "missing_candles": len(missing_index),

        "duplicate_count": duplicate_count,

        "coverage_pct": (
            len(test_df) / len(expected_index) * 100
        ),

    }])

    quality.to_csv(
        f"{OUTPUT_DIR}/data_quality.csv",
        index=False,
    )

    if len(missing_index):

        missing_df = pd.DataFrame({
            "missing_datetime": missing_index
        })

        missing_df.to_csv(
            f"{OUTPUT_DIR}/missing_candles.csv",
            index=False,
        )

    print("\n================================")
    print("DATA QUALITY")
    print("================================")

    print(
        quality.to_string(index=False)
    )

    if (
        len(missing_index)
        and __import__("config").FAIL_ON_MISSING_CANDLES
    ):

        raise RuntimeError(
            f"Data incomplete: {len(missing_index)} "
            "missing 1-minute candles. "
            "See output/missing_candles.csv"
        )

    # Calculate EMA using warmup candles
    df["ema20"] = df["close"].ewm(
        span=20,
        adjust=False,
        min_periods=20,
    ).mean()

    df.to_csv(
        f"{OUTPUT_DIR}/market_data_with_warmup.csv"
    )

    # Return only the exact backtest period
    test_df = df.loc[
        (df.index >= start)
        & (df.index < end)
    ].copy()

    test_df.to_csv(
        f"{OUTPUT_DIR}/market_data.csv"
    )

    print("\nData download completed.")
    print("Backtest candles:", len(test_df))

    return test_df
