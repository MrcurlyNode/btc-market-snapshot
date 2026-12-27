# btc-market-snapshot

A zero-dependency Python 3 CLI that prints a live Bitcoin (or any USDT/USDC pair) market snapshot: spot and mark price, perp basis (premium vs spot), 24h change and volume, perpetual funding rate (raw and annualized), open interest, and the best bid/ask spread.

Bybit is queried first. If Bybit is unreachable or returns an error, the tool automatically falls back to OKX so it keeps working across regions.

## Requirements

- Python 3.9+
- No third-party packages. The tool uses only the standard library (`urllib.request`, `json`, `argparse`, `dataclasses`).

## Quick start

```bash
git clone https://github.com/MrcurlyNode/btc-market-snapshot.git
cd btc-market-snapshot
python3 btc_snapshot.py
```

## Example output

```
BTC Market Snapshot
────────────────────────────────────────────
Exchange        bybit
Symbol          BTCUSDT
Fetched (UTC)   2026-12-03 21:36:12 UTC

Spot price      54,002.70 USDT
Mark price      54,010.00 USDT
Perp basis      +1.35 bps  (mark vs spot)
24h change      -10.00%
24h volume      40,000.25 BTC  (2.10B USDT)

Funding rate    0.0050%  (0.00005000)
Funding APR     +5.47%  (every 8h, simple APR)
Next funding    2026-12-04 00:00:00 UTC
Open interest   75,000.50 BTC  (4.05B USDT)

Best bid        54,000.00
Best ask        54,005.40
Spread          5.40 USDT  (1.00 bps)
```

Machine-readable mode:

```bash
python3 btc_snapshot.py --json
```

```json
{
  "exchange": "bybit",
  "symbol": "BTCUSDT",
  "spot_price": 54002.7,
  "mark_price": 54010.0,
  "change_24h_pct": -10.0,
  "volume_24h_base": 40000.25,
  "volume_24h_quote": 2100000000.5,
  "funding_rate": 0.00005,
  "next_funding_time_utc": "2026-12-04 00:00:00 UTC",
  "open_interest_base": 75000.5,
  "open_interest_quote": 4050000000.0,
  "bid": 54000.0,
  "ask": 54005.4,
  "spread": 5.4,
  "spread_bps": 1.0,
  "basis_bps": 1.35,
  "funding_interval_hours": 8.0,
  "funding_rate_annualized_pct": 5.475
}
```

## CLI options

| Option | Default | Description |
| --- | --- | --- |
| `--symbol` | `BTCUSDT` | Trading pair. Accepts compact (`ETHUSDT`) or dashed (`ETH-USDT`) forms. |
| `--exchange` | `auto` | `auto` (Bybit, then OKX), or force `bybit` / `okx`. |
| `--json` | off | Print a JSON object instead of the aligned table. |
| `--csv` | off | Print a CSV header plus one data row (mutually exclusive with `--json`). |
| `--no-header` | off | With `--csv`, print only the data row so it can be appended to an existing file. |
| `--watch SECONDS` | off | Refresh every SECONDS (> 0) until interrupted with Ctrl-C. A failed refresh is reported on stderr and the loop continues. |
| `--count N` | unlimited | With `--watch`, stop after N snapshots. |

```bash
python3 btc_snapshot.py --symbol ETHUSDT
python3 btc_snapshot.py --exchange okx --json
```

### Logging a time series to CSV

`--csv` uses a stable column order (the same keys as the JSON output), so repeated runs can be appended into one file for later analysis in a spreadsheet or pandas. Empty cells mean the venue did not provide that value (for example, OKX quote-denominated open interest).

```bash
# Create the file with a header once, then append one row per run.
python3 btc_snapshot.py --csv > btc_snapshots.csv
python3 btc_snapshot.py --csv --no-header >> btc_snapshots.csv
```

Example cron entry that records a snapshot every 15 minutes (adjust the path to your checkout):

```cron
*/15 * * * * cd /path/to/btc-market-snapshot && python3 btc_snapshot.py --csv --no-header >> btc_snapshots.csv 2>> btc_snapshots.err
```

Watch mode refreshes in place of re-running the command by hand:

```bash
python3 btc_snapshot.py --watch 30                       # table every 30 seconds
python3 btc_snapshot.py --watch 60 --count 10 --csv      # 10 CSV rows, header printed once
```

Perp basis is the premium of the perpetual mark price over spot, in basis points: (mark - spot) / spot * 10_000. A positive value means the perp trades above spot (longs are paying up); a negative value means it trades at a discount. Read it together with the funding rate: funding settles periodically, while basis shows the premium right now.

> Note: basis_bps was added as the last CSV column. If you are appending to a CSV file created by an older version, start a new file (or add the column to the old header) so the columns line up.

Funding APR annualizes the current funding rate so different venues and symbols can be compared on one scale: funding_rate * (365 * 24 / interval_hours) * 100. It is a simple (non-compounded) rate that assumes the current rate stays constant, so treat it as a carry indicator, not a forecast. The funding interval is read from Bybit's instruments-info endpoint (fundingInterval, in minutes) or inferred from OKX's fundingTime and nextFundingTime. Most majors settle every 8h, but some altcoins settle every 4h or 1h, which is why the interval matters. If the interval cannot be determined, both fields are null in JSON, empty in CSV, and shown as n/a in the table.

> Note: funding_interval_hours and funding_rate_annualized_pct were added as the last two CSV columns. Start a new CSV file (or extend the old header) when upgrading from an older version.

Spread is reported both in quote currency and in basis points relative to the mid price: `(ask - bid) / mid * 10_000`.

Funding timestamps are always shown in UTC.

## Tests

Tests mock HTTP responses and run fully offline:

```bash
python3 -m unittest discover -s tests -v
```

## How it works

1. **Bybit (primary)** — one spot ticker and one linear perpetual ticker cover last/mark price, 24h change, volume, funding, next funding time, open interest, and the top of book. The linear instruments-info endpoint supplies the funding interval; if that call fails, the snapshot is still returned without the annualized funding fields.
2. **OKX (fallback)** — spot ticker, mark price, funding rate, and open interest endpoints are combined into the same snapshot shape.

Public market-data endpoints only. No API keys and no account data.

## License

MIT License. Copyright (c) 2026 Mr.Curly.
