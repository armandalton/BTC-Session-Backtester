from datetime import datetime, timezone

# =========================
# MARKET
# =========================

BASE_URL = "https://fapi.xt.com"
SYMBOL = "btc_usdt"
INTERVAL = "1m"

# 6 months of historical data
MONTHS_BACK = 6

# EMA
EMA_PERIOD = 20

# =========================
# SESSIONS
# =========================

SESSIONS = {
    "TOKYO": {
        "timezone": "Asia/Tokyo",
        "start": "09:00",
        "end": "18:00",
    },
    "LONDON": {
        "timezone": "Europe/London",
        "start": "08:00",
        "end": "17:00",
    },
    "NEW_YORK": {
        "timezone": "America/New_York",
        "start": "08:00",
        "end": "17:00",
    },
}

# Crypto trades 7 days a week.
INCLUDE_WEEKENDS = True

# =========================
# BACKTEST
# =========================

STOP_LOSSES = [0.005, 0.01, 0.015]

RISK_REWARDS = [2, 3]

# Previous backtest assumptions
FEE_PER_SIDE = 0.0005
SLIPPAGE_PER_SIDE = 0.0001

# Conservative same-candle execution
STOP_FIRST_IF_BOTH_HIT = True

# Initial EMA warmup history
WARMUP_DAYS = 3

# =========================
# OUTPUT
# =========================

OUTPUT_DIR = "output"