# Live GAP strategy backtest (Kite Connect data): 2023-10-30 to 2026-12-15

Funds Rs 1,000,000 (compounding), 7% per trade, costs 0.5% + Rs 47 per trade (estimate). OI test: on (OI values found for 74 option contract-days).

**Net PnL Rs -165,042 (-16.5% on funds)**, max drawdown Rs -176,968 (-17.5%, day-end), winning days 1 / 11

## By strategy

| strategy | trades | win_pct | gross_pnl | costs | net_pnl | avg_ret_pct | profit_factor |
|---|---|---|---|---|---|---|---|
| ALL | 19 | 15.8 | -157930 | 7112 | -165042 | -11.43 | 0.24 |
| GAPL | 13 | 23.1 | -128019 | 4968 | -132987 | -12.67 | 0.28 |
| GAPS | 6 | 0.0 | -29911 | 2144 | -32055 | -8.74 | 0.0 |

## Exit reasons

| strategy | reason | trades | win_pct | gross_pnl | costs | net_pnl | avg_ret_pct | profit_factor |
|---|---|---|---|---|---|---|---|---|
| GAPL | TARGET | 1 | 100.0 | 27828 | 464 | 27364 | 40.0 | inf |
| GAPL | TIME | 12 | 16.7 | -155847 | 4503 | -160350 | -17.06 | 0.13 |
| GAPS | TIME | 6 | 0.0 | -29911 | 2144 | -32055 | -8.74 | 0.0 |

**Note: Kite returned no 1-minute candles for 10 setups (dates 2023-11-12 to 2024-11-01).**  Kite has no 1-minute candles for these days (expired contracts are not listed) - those days are NOT tested; a longer test needs another 1-minute source.

## Setups not traded

| strategy | reason | count |
|---|---|---|
| GAPL | 30% fund limit | 1 |
| GAPL | cheap option, OI below 1000 lots; price at or below Rs 1 | 1 |
| GAPL | day loss stop | 1 |
| GAPL | expired contract (not in Kite list) | 1268 |
| GAPL | level not touched in the entry window | 2664 |
| GAPL | no option contracts in the Kite list | 24 |
| GAPL | no stock minute candles | 9 |
| GAPS | cheap option, OI below 1000 lots | 3 |
| GAPS | expired contract (not in Kite list) | 640 |
| GAPS | level not touched in the entry window | 768 |
| GAPS | no candles before 09:30 | 1 |
| GAPS | no option contracts in the Kite list | 15 |
| GAPS | no stock minute candles | 1 |
| GAPS | touched before 09:30 | 748 |
