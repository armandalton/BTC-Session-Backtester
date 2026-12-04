
# ==========================================
# BTC SESSION EMA20 BACKTEST CONFIGURATION
# ==========================================

BASE_URL = "https://fapi.xt.com"

SYMBOL = "btc_usdt"
INTERVAL = "1m"

MONTHS_BACK = 6

EMA_PERIOD = 20
WARMUP_DAYS = 3

# XT API maximum candle limit
API_LIMIT = 1500

# Session times are local to each market.
# DST is automatically handled.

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

INCLUDE_WEEKENDS = True

# Stop loss configurations
STOP_LOSSES = [
    0.005,
    0.010,
    0.015,
]

# Risk / Reward configurations
RISK_REWARDS = [
    2,
    3,
]

# Trading costs
FEE_PER_SIDE = 0.0005
SLIPPAGE_PER_SIDE = 0.0001

# If stop and target are both hit
# in one candle, stop wins.
STOP_FIRST_IF_BOTH_HIT = True

# Data quality
# Do not stop the entire backtest because
# of a small number of missing candles.
# Missing candles are still reported.
FAIL_ON_MISSING_CANDLES = False

# Output
OUTPUT_DIR = "output"

# All calculations use UTC internally.
