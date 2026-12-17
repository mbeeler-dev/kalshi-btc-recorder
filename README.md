# Kalshi BTC 15-minute recorder

A read-only recorder and dashboard for Kalshi's "Bitcoin up or down in 15 minutes" markets (series `KXBTC15M`). It never places trades and needs no API key.

## Run it
Needs Python 3.9+. Uses only the standard library, so there's nothing to install.

```
python3 recorder.py --demo   # preview with fake data (a week of history, 30x speed)
python3 recorder.py          # live: real Kalshi + exchange prices, every 30s
```
Open **http://localhost:8765**. Leave it running (stop with Ctrl+C). Restarting picks up where it stopped.

## What it records
- **Stand-in price**: the median BTC price from Coinbase, Kraken and Bitstamp. Kalshi settles on CF Benchmarks' BRTI, so this is only an approximation.
- **Each tick** (`data/ticks.jsonl`): BTC price, Yes bid/ask in cents, target, and time left.
- **Each settled window** (`data/windows.jsonl` + `notes/<date time>.md`): the official result, whether the stand-in called it correctly, the gap between price and target at open, and the Yes price at open. You can open `notes/` as an Obsidian vault.

## Dashboard
- Top bar: live price, countdown, Yes cost, target
- Price chart with the target line
- Scoreboard: windows, Up %, stand-in agreement, average gap, and progress toward the 7-day goal
- Ring: every window plotted by time of day (around the ring) and by day (around the tube)
- Grid of the latest 35 results

## Phase 3 (model + backtest)
After a week of data, `data/windows.jsonl` and `data/ticks.jsonl` are what you'd backtest against. Include Kalshi's fees and the bid/ask spread in any backtest. Most strategies that look good on paper stop working once you count them.

## Notes
- Prices from Kalshi are in cents (52 = 52¢ = about a 52% implied chance of Up).
- If Kalshi changes its API fields, edit `open_market()` and `settled_result()` in `recorder.py`.
