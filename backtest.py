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
    