# XT BTCUSDT Session Backtester

Python backtester for XT USDT-margined BTCUSDT 1-minute futures candles.

## Files
- `backtest.py`: downloads and validates XT candles, runs the strategy tests and writes reports.
- `requirements.txt`: pinned major-version dependency ranges.
- `.github/workflows/backtest.yml`: manually triggered GitHub Actions workflow.

## Run on GitHub
1. Keep `backtest.py` and `requirements.txt` in the repository root.
2. Keep the workflow at `.github/workflows/backtest.yml` (exact path).
3. Open **Actions**.
4. Choose **XT BTC Session Backtest**.
5. Click **Run workflow**, choose UTC start and exclusive end dates, then run.
6. Download the `xt-btc-backtest-results` artifact.

## Output files
- `REPORT.md`
- `summary.csv` and `summary.json`
- `all_trades.csv`
- `all_opportunities.csv`
- `skipped_trades.csv`
- `data_quality.json`
- `config.json`
- `xt_btcusdt_1m.csv`
- equity curve PNGs (when closed trades exist)

## Strategy assumptions
- London session: 08:00 Europe/London.
- New York session: 09:30 America/New_York.
- Signal window: 90 minutes.
- Starting equity: $200 per strategy/RR experiment.
- Risk: 2.5% of current equity; leverage cap: 10x.
- Taker fee: 0.05% each side; adverse slippage: 0.01% each side.
- Stop buffer: 1% of structural stop distance.
- RR scenarios: 2R and 3R.
- Funding is not included.
- If SL and TP are both touched in one 1-minute candle, the backtest assumes SL first.
- Data coverage below 98% causes the run to stop rather than publish misleading performance results.

These are configurable modelling assumptions, not a representation of your XT account's actual fees or fills. Backtest results are historical simulations and do not predict future performance.