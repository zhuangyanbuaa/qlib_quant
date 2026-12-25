# Daily price ingestion

Phase 2 replaces the legacy global-lock downloader with a bounded,
provider-neutral pipeline.

## Data flow

```text
NYSE completed-session clock
  → DuckDB latest date per symbol
  → group by incremental start date
  → bounded provider batches
  → rate limit + daily budget + retry/backoff
  → canonical DailyPrice validation
  → immutable Parquet append
  → DuckDB view refresh
  → quality report and downstream gate
```

Yahoo Finance is the first adapter, not a domain dependency. The service only
knows the `DailyPriceProvider` protocol, so another licensed source can be added
without changing storage or downstream strategy code.

## Completed-session rule

The XNYS exchange calendar supplies actual session closes, including holidays
and early closes. A daily bar becomes eligible 30 minutes after its official
close. Provider rows after the latest eligible session are discarded.

The provider `end` date is treated as exclusive. Incremental downloads overlap
the previous two sessions so upstream revisions can be appended as new raw
versions. The DuckDB view selects the newest fetched version while preserving
all raw history.

Write rule for re-fetched bars (compared with the stored latest version of the
same symbol and session): no stored version is written as usual; a maximum
relative OHLC difference of 2% or less is not written (no warning); a larger
difference is written as a new version with `available_at_utc` set to the run
start and the `provider_revision` quality flag. Dividend-adjustment seams are
not repaired.

After each run, requested symbols are checked with `split_basis_mismatches`
(a recent split whose earlier history is still on the pre-split basis). Hits
are re-fetched from their earliest stored session through the same provider
guard and written by the rule above. If the re-fetch fails, exceeds the call
budget, or the provider still returns the old basis, the symbol gets
`warnings[symbol] = "split_refresh_pending"` (run status `DEGRADED`, never
`failed`) and the next run retries. `data update-prices --full-refresh`
re-fetches each selected symbol from its earliest stored session and writes
only changed bars. Use it with an explicit `--symbols` list: refetching every stored
symbol at once is bounded by the daily call budget and can fail partway.

## Failure behavior

- Provider calls use configured batches, bounded workers, a sliding one-minute
  rate limit, a daily call budget, exponential backoff, and jitter.
- A failed batch never deletes or replaces last-known-good Parquet.
- SPY and QQQ are mandatory core symbols and are automatically included.
- If a core symbol is not current, the run is `BLOCKED`.
- If the configured fraction of requested symbols fails, the run is `BLOCKED`.
- Non-core partial failures or stale symbols produce `DEGRADED`.
- Clean coverage produces `SUCCESS`.

`BLOCKED` causes the CLI to exit with status 2 so schedulers cannot mistake the
run for success.

## Configuration

Operational limits live in `configs/sources/prices.yaml`:

```yaml
batch_size: 25
max_workers: 2
calls_per_minute: 30
daily_call_budget: 500
overlap_sessions: 2
stale_after_sessions: 1
max_failure_fraction: 0.10
```

The configured market proxies and sector ETFs are stored in the same
`daily_prices` contract. Point-in-time economic releases such as FRED series
will use `MacroObservation` through a separate future adapter.

## Commands

Update the configured market and sector symbols:

```bash
uv run quant data update-prices
```

Update selected symbols; SPY and QQQ are included automatically:

```bash
uv run quant data update-prices --symbols AAPL,MSFT,NVDA
```

Update symbols from the separate AI satellite layer:

```bash
uv run quant data update-prices --universe configs/universe/ai_satellite_watchlist.yaml
```

Update every symbol already stored:

```bash
uv run quant data update-prices --all-stored
```

Plan or run a bounded historical backfill for all configured formal universes
now defaults to core AI, AI satellite, and hedge overlay:

```bash
python scripts/backfill_universe_prices.py --max-chunks 0
python scripts/backfill_universe_prices.py --execute --max-chunks 1
```

Freeze a research snapshot (`--end` defaults to the latest completed session), then check it
against the raw layer (writes `data/reports/data_gate/<run_id>/`). `data-gate` needs the 12
sector ETFs, SPY, `^VIX`, `^VIX3M`, HYG and IEF in the snapshot, and raw history for them
covering the dev period; SOXL and SOXS are needed to pass the split check.

The backfill below covers only the symbols whose raw history starts in 2021 on the current data
device. On an empty data directory, add the other symbols to it; do not backfill symbols that
already have 2009+ history, a refetch on a later adjustment basis leaves seams.

```bash
uv run quant data update-prices --backfill-start 2009-01-01 \
  --symbols 'HYG,IEF,SOXL,SOXS,^VIX3M'
uv run quant data price-snapshot --start 2009-01-01 \
  --symbols 'SOXX,XLK,VOX,XLY,XLP,XLV,XLF,XLI,XLE,XLU,XLB,VNQ,SPY,QQQ,^VIX,^VIX3M,HYG,IEF,SOXL,SOXS'
uv run quant backtest data-gate --snapshot-run-id <run_id>
```

Each run writes
`data/reports/quality/price-update-<run_id>.json` with requested, updated,
unchanged, empty, stale, and failed symbols; missing-session counts; provider
calls; rows and files written; gate status; and blocking reasons.
