# XT BTCUSDT Session Backtest

## Files
- `backtest.py`: downloads public XT Futures 1m candles and runs the backtests.
- `.github/workflows/backtest.yml`: runs it from GitHub Actions.
- `requirements.txt`: Python dependencies.

## Run
1. Upload `backtest.py`, `requirements.txt`, and `.github/workflows/backtest.yml` to the root of your GitHub repository, preserving the workflow folder path.
2. Open the repository's **Actions** tab.
3. Select **XT BTC Session Backtest**.
4. Click **Run workflow**. Default range is 2026-10-03 through 2026-12-02 UTC (end date is exclusive).
5. When complete, open the run and download artifact `xt-btc-backtest-results`.
6. Send `REPORT.md`, `summary.csv`, and `all_trades.csv` here for review.

## Assumptions to review
- London starts 08:00 local time; New York starts 09:30 local time; timezone/DST handled by Python.
- 90-minute signal window.
- Initial balance $200; risk 2.5% of current equity; leverage cap 10x.
- Taker fee default 0.05% each side and adverse slippage default 0.01% each side. These are configurable assumptions, not a claim about your XT fee tier.
- Stop buffer is 1% of structural stop distance.
- Funding is NOT included in this first version. This is disclosed in the report.
- Each strategy/session/RR test has its own independent equity curve.
- The script refuses to publish a normal report if data coverage is below 98%.

## Important
The XT public kline API documents a maximum limit of 1500 candles per request and returns `t/o/h/l/c/a/v`. The script paginates automatically. If XT changes its response format or blocks GitHub-hosted requests, the Action will fail and show the error in its log; no fabricated data is used.
