# Futu watchlist on the dashboard, and R0.2 / R0.5 from it

Date: 2026-12-23. Status: v2 after Sonnet cross-review (22 items, all folded in below);
D1 / D2 proposals adopted 2026-12-23 (user: "审查完直接派给 Sonnet 实作").
Input: the user's regrouped Futu watchlist (export of 2026-12-22): 14 groups, 214 unique symbols,
231 removed, 41 added. Copied into the repo as `docs/plans/assets/futu_watchlist_2026-12-22.md`
with its sha256 recorded in `futu_watchlist.yaml` (the original path is outside the repo).
Related: `docs/plans/2026-12-12-conservative-rotation.md` (v3). This plan delivers the price
coverage part of R0.2 and R0.5's `rotation_leaders.yaml`. Not covered, left to R0: the new
research snapshot + run ID, the item-15 data gate (SOXL / SOXS split checks, zero-OHLC share,
^VIX3M length) and the item-16 adjustment-seam sensitivity.

## User decisions

2026-12-23:
1. Scope: a "自选" dashboard tab, plus folding the list into R0.2 / R0.5.
2. Non-US symbols via the existing Yahoo path where a Yahoo ticker exists; display only.
3. Semiconductor `rotation_leaders`: NVDA AMD AVGO TSM MU ASML LRCX MRVL.
4. Symbols removed from Futu that are still in repo universes leave the live research watchlists.

Adopted as proposed (2026-12-23):
- **D1.** HPE, MXL, NVTS are removed in Futu but are leveraged-pair underlyings in
  `leverage_overlay_universe.yaml`. Retiring them stops their daily price updates, so those three
  pairs would run on stale prices. Proposal: keep the three active until the leverage overlay is
  reviewed (no strategy change now).
- **D2.** Retirement takes four files below their `selection_policy.minimum_size`:
  ai_watchlist 57/70, internet_platform 14/20, space_satellite 2/5, power_energy_satellite 0/3.
  Proposal: lower each `minimum_size` to the new active count and bump `version`;
  `power_energy_satellite` (now empty) leaves `configs/reports/daily_digest.yaml`
  `universe_paths` (file kept for history), with the digest test count updated.

## Constraints carried from AGENTS.md

- Display data never feeds a rule, gate or backtest.
- Raw price Parquet is append-only, so nothing is written until a mapping is proven (T0).
- `available_at_utc` must not precede the bar's true completion (see "Excluded from ingestion").
- The dashboard renders a script-written JSON and computes nothing.
- Every schema / config change ships tests.

## Excluded from ingestion (review #1)

The price layer stamps every bar with the NYSE close (`ingestion/prices.py:403`). That time is
too early for instruments that close later: BTC (UTC midnight; a post-close fetch stores a partial
bar that a revision only fixes past 2 %), FX and dollar index (~17:00 ET), CME futures
(~17:00 ET). These are therefore **not fetched**: USDindex, USDJPY, XAUUSD, CLmain, BTC show
"仅富途" like the `LIST*` boards. HK / CN / JP / KR stocks and indexes close before the NYSE
close, so the NYSE-close stamp is late, i.e. conservative; they are fetched. US indexes (^RUT,
^VIX, ^SOX, ^TNX) close with NYSE. Per-instrument close rules are a later plan if wanted.

## Known display limits (review #13)

Non-US bars are stored only on NYSE session dates (`ingestion/yahoo.py` drops the rest): their
1D after a local holiday spans several days, MA50 = 50 NYSE-dated rows, lag is counted in NYSE
sessions. The page labels non-US returns "近似". Yields (^TNX) change in basis points, not %.

## Tasks

### T0 — Mapping probe, no Parquet writes (review #11)
- A scratch script calls the Yahoo adapter's fetch directly (not `update-prices`), one budgeted
  call set, and writes nothing to `data/`.
- A mapping is accepted only if the last close is within 2 % of the Futu close the user reads
  off for that day, and the first trading date is plausible. ANT, SPCX, P, SKHY, ATEYY are
  checked by hand this way ("P" was Pandora on Yahoo; Everpure's history sits under PSTG).
- Candidate mapping: .RUT ^RUT · .VIX ^VIX · .SOX ^SOX · US10Y ^TNX · .N225 ^N225 · .KOSPI ^KS11
  · 800000 ^HSI · 000300 000300.SS · 00700 0700.HK · 002594 002594.SZ · 601127 601127.SS ·
  688256 688256.SS · 8035 8035.T · 285A 285A.T · 7203 7203.T · BRK.B BRK-B.
  US12M: none. Excluded list above: none.
- Results table (symbol, Yahoo ticker, accepted, first date, close check) recorded here.
  Persistently empty or rejected symbols get `yahoo_symbol: null` and are never requested.

### T1 — `configs/universe/futu_watchlist.yaml` + model
- `FutuWatchlistConfig` in `universe/config.py` (`extra="forbid"`, frozen): `version`,
  `source_file` (repo path), `source_sha256`, `exported_on`, `groups[]` (`key`, `name`, `note`,
  `members[]`: `futu_code`, `yahoo_symbol | null`, `name`, `kind` ∈ {equity, etf, index, yield,
  futu_only, leveraged}).
- `yahoo_symbol` is stored verbatim: no `.replace(".", "-")` (review #9).
- Validators: unique group keys; no repeat inside a group; only `daily` repeats other groups;
  `futu_only` ⇒ `yahoo_symbol: null`.
- Tests: 14 groups in file order with sizes 19/12/11/12/21/3/11/13/20/33/39/27/4/8; 214 unique
  outside `daily`; `daily` ⊆ the rest; each validator rejects a bad fixture; sha256 matches the
  copied asset.

### T2 — Prices (R0.2 coverage)
- Rotation inputs SOXX, VOX, VNQ, HYG, IEF, ^VIX3M, SOXL, SOXS, RSP, SPHB, SPLV are added as
  `proxies` in `configs/reports/daily_digest.yaml` (review #2). They then ride the existing
  non-critical `context_prices` path and update daily. They are **not** critical; R4 adds the
  gate-input freshness check, as v3 already states. `prices.yaml` `default_symbols` unchanged.
- Watchlist symbols: new function `watchlist_price_symbols(config) -> tuple[str, ...]` (non-null
  `yahoo_symbol`, minus symbols already requested by the pipeline). No copied symbol list in any
  YAML (review #10).
- Pipeline (revised after code review #3): proxies stay in `update_context_prices`; watchlist symbols
  get their own stage `update_watchlist_prices` (`core_symbols=()`, shared guard, catches its own
  errors). Its status, including DEGRADED / UNAVAILABLE / BLOCKED, is excluded from the run-level
  DEGRADED roll-up; it never blocks. An unreadable `futu_watchlist.yaml` logs a warning and means
  no watchlist fetch and no report (`watchlist_report: skipped`).
- Backfill: one manual `quant data update-prices --symbols <generated list>` with core symbols
  disabled the same way; missing symbols start at `bootstrap_start` automatically. Do not use
  `scripts/backfill_universe_prices.py` (review #9). Expected ≈ 9 batches of 25 plus split
  refreshes, well under the shared Yahoo budget of 500 (budget is per provider in SQLite,
  review #20); actual `provider_calls` recorded at the checkpoint.
- Pipeline reuse fingerprint (`pipeline.py` ~145-165) gains `futu_watchlist.yaml`,
  `rotation_leaders.yaml`, `daily_digest.yaml` if missing (review #14). Test: changing one of
  them invalidates reuse.
- Tests: context stage requests proxies + watchlist symbols with `core_symbols=()`; a raising
  watchlist fetch yields `UNAVAILABLE`, not FAILED; generated list has no excluded or null
  symbols and keeps `0700.HK` verbatim.

### T3 — `configs/universe/rotation_leaders.yaml` (R0.5)
- Keys = `sector_signal_map.yaml` sector keys; each entry `symbol`, `review_date: 2026-12-22`.
- semiconductors NVDA AMD AVGO TSM MU ASML LRCX MRVL · technology MSFT AAPL ORCL · communication
  GOOGL META NFLX · consumer_discretionary AMZN TSLA BKNG · financials JPM GS V · health_care LLY
  UNH ISRG · industrials GEV ETN PWR · utilities VST CEG NEE · energy XOM COP OXY ·
  consumer_staples COST WMT PG · materials LIN MP FCX · real_estate PLD DLR EQIX.
- Validators (review #18): exactly 8 semiconductors, exactly 3 per other sector; key ∈
  `sector_signal_etf`; each symbol present in `futu_watchlist.yaml` with a non-null
  `yahoo_symbol`.
- Readers: the R4 scan and, as a display badge, the watchlist report. The v3 R0.5 line is amended
  to say so. Boundary: implement R0.1's per-layer ban map now in
  `tests/unit/test_layer_boundaries.py` with the rule "`backtest` and `models` do not read
  `rotation_leaders`" (plus the R0.1 rules themselves, which have no current violations).
- Mark "Fill `rotation_leaders.yaml`" done in v3 "User actions needed".

### T4 — Retire removed symbols from live watchlists (after D1, D2)
- Count (review #7): 81 "✓" rows. HPQ is only in `backtest_core` (untouched). The other 80 sit
  in 7 files: ai_watchlist 28, ai_satellite_watchlist 23, internet_platform_watchlist 13,
  hedge_overlay 6 (incl. C, which stays in `backtest_core`), space_satellite_watchlist 6,
  power_energy_satellite 3, crypto_compute_watchlist 1. Minus D1's three if accepted (HPE in
  ai_watchlist; MXL, NVTS in ai_satellite_watchlist).
- Each retired member gets `end_date: 2026-12-21` (inclusive bound, so the 2026-12-22 session
  already excludes it; review #15) and `retired_reason: futu_regroup_2026-12-22`. If the schema
  forbids the extra field, add it as optional with a test. Bump each file's `version`.
- D2 changes as decided.
- Untouched: `backtest_core.yaml`, `leverage_overlay_universe.yaml`, `futu_candidates_raw.yaml`,
  `raw_review_watchlist.yaml` (non-"✓" removed symbols such as QS, EUV, RMBS stay where they are).
- Fixture `tests/fixtures/futu_removed_2026-12-22.txt` (81 symbols).
- Tests, per file: `active_members(2026-12-22)` contains no retired symbol;
  `active_members(2026-12-01)` count unchanged from before; active count ≥ `minimum_size`;
  leverage underlyings HPE / MXL / NVTS still active (if D1 accepted); `resolve_digest_universe`
  and `load_decision_universe` run on the new files.

### T5 — `quant decision watchlist` → `watchlist.json`
- `decision/watchlist.py`, modelled on `decision/rotation.py`; written with
  `write_decision_table_report(stem="watchlist")`, so the path is
  `<session>/<run_id>/watchlist.json` and the dashboard's `_latest_json` finds it (review #8).
- `high_close_252` added to `features/technical.py`: per symbol, window includes the current bar,
  `min_periods=252`, **not** added to `required_features` (review #12). Test in
  `tests/unit/test_technical_features.py`; confirm no column whitelist in `models/datasets.py`
  or `strategy/*` breaks.
- Per member: group, futu_code, yahoo_symbol, kind, name, `last_session`, `close`, change 1 / 5 /
  20 sessions (`pct`, or `bp` for kind `yield`), close vs `ma50` / `ma200` (from
  `build_technical_features`), distance to `high_close_252`, last 60 closes, `rotation_leader`,
  `approximate` (non-US), `data_status` ∈ {ok, stale, insufficient_history, no_mapping, no_data},
  `lag_sessions`.
- Header: `as_of_session`, `run_id`, `data_cutoff_utc`, `generated_at_utc`, context-price stage
  status.
- Critical prices (review #21): the report does not call `require_critical_prices`; it reads the
  snapshot with the quality mask only, because it gates nothing. If SPY / QQQ are missing their
  rows show `no_data` like any other.
- Tests: hand-built bars → expected changes / MA states / distance; `available_at_utc > cutoff`
  ignored; future-shuffle unchanged; null mapping → `no_mapping`; 100 bars → MA200 and 52-week
  fields null with `insufficient_history`; old last bar → `stale` with the right lag; yield in bp.

### T6 — Dashboard tab "自选"
- New 9th tab "自选" (Chinese; existing English tabs unchanged, per v3 2026-12-20). Group
  selector (default `daily`), table: name / code, close, 1D / 5D / 20D, MA50 / MA200 state,
  distance to 52-week high, sparkline (`st.column_config.LineChartColumn`), status. "R" for
  rotation leaders, "近似" for non-US, "仅富途" for `futu_only`. Header: run_id, generation
  time, stale / no-data counts. Missing report → `st.info` with the command.
- Table built by a pure `_prepare_watchlist_frame(report)`; tests at that level, as in
  `tests/unit/test_dashboard_news.py` (review #19): fixture numbers pass through unchanged,
  badges, missing-report path. One `streamlit.testing.v1.AppTest` smoke that the tab renders.

### T7 — Smoke path (review #22)
- `decision watchlist` runs inside the pipeline's report builder after the daily reports. Its
  failure is logged, leaves no `watchlist.json`, and the tab shows `st.info`; it never blocks.
- The AGENTS.md end-to-end smoke still passes and produces `watchlist.json`.

## Checkpoint W (stop and report)

T0 results table, first-date table for new symbols, actual `provider_calls`, T4 per-file counts
before / after, full test run, a screenshot of the "自选" tab via `/preflight`.

## Not in scope

Per-instrument close rules (BTC, FX, futures), sector gate states per row (needs R2), sector
heatmap, Futu OpenAPI sync, Futu board data, a 1-year Treasury yield source, pruning
`backtest_core.yaml` or `leverage_overlay_universe.yaml`, any rule that reads watchlist data,
R0's snapshot / data gate / adjustment-seam items.

## Results (implementation, 2026-12-23)

### T0 — mapping probe (one budgeted run, 205 Yahoo symbols in 9 batches of ≤25, nothing written to `data/`)

Futu prices could not be read, so acceptance rule = bars returned AND Yahoo name matches the Futu name. `last` = last bar in the 2026-11-20..2026-12-22 probe window. 199 accepted, 6 not accepted (below). Not requested (no Yahoo ticker): USDindex, USDJPY, XAUUSD, CLmain, BTC, US12M, LIST2548, LIST23979, LIST23925.

Not accepted (`yahoo_symbol: null`):

| Futu | Yahoo tried | Yahoo name | first date seen | last close | why |
|---|---|---|---|---|---|
| ANT | ANT | Anthropic, PBC | 2026-11-19 | 148.5 (2026-12-21) | confirmed by user 2026-12-23 |
| SPCX | SPCX | Space Exploration Technologies  | 2026-06-12 | 151.77000427246094 (2026-12-21) | confirmed by user 2026-12-23 |
| P | P | Everpure, Inc. | 2015-10-06 | 137.1699981689453 (2026-12-21) | confirmed by user 2026-12-23 (Futu note says Everpure = ex-Pure Storage) |
| SKHY | SKHY | SK hynix Inc. | 2026-07-10 | 131.3699951171875 (2026-12-21) | confirmed by user 2026-12-23 |
| ATEYY | ATEYY | Advantest Corp. | 2001-09-18 | 186.00999450683594 (2026-12-21) | confirmed by user 2026-12-23 |
| 000300 | 000300.SS | CSI 300 Index | 2021-03-11 | no bars returned | empty in the batch; not retried |

Accepted (name matched, bars returned):

| Futu | Yahoo | last | close | Yahoo name |
|---|---|---|---|---|
| SPY | SPY | 2026-12-21 | 731.48 | State Street SPDR S&P 500 ETF T |
| QQQ | QQQ | 2026-12-21 | 677.99 | Invesco QQQ Trust, Series 1 |
| RSP | RSP | 2026-12-21 | 214.79 | Invesco S&P 500 Equal Weight ET |
| .RUT | ^RUT | 2026-12-21 | 2695.66 | Russell 2000 |
| .VIX | ^VIX | 2026-12-21 | 17.00 | CBOE Volatility Index |
| US10Y | ^TNX | 2026-12-21 | 5.01 | 10-Year Bond |
| SOXX | SOXX | 2026-12-21 | 147.52 | iShares PHLX SOX Semiconductor  |
| SOXL | SOXL | 2026-12-21 | 44.24 | Direxion Daily Semiconductor Bu |
| IGV | IGV | 2026-12-21 | 104.61 | iShares Expanded Tech-Software  |
| NVDA | NVDA | 2026-12-21 | 141.44 | NVIDIA Corporation |
| MU | MU | 2026-12-21 | 800.00 | Micron Technology, Inc. |
| .N225 | ^N225 | 2026-12-21 | 61438.76 | Nikkei 225 |
| .KOSPI | ^KS11 | 2026-12-21 | 5290.34 | KOSPI Composite Index |
| .SOX | ^SOX | 2026-12-21 | 10125.62 | PHLX Semiconductor |
| HYG | HYG | 2026-12-21 | 76.16 | iShares iBoxx $ High Yield Corp |
| IEF | IEF | 2026-12-21 | 90.72 | iShares 7-10 Year Treasury Bond |
| IWF | IWF | 2026-12-21 | 113.65 | iShares Russell 1000 Growth Fun |
| IWD | IWD | 2026-12-21 | 251.73 | iShares Russell 1000 Value Inde |
| SPHB | SPHB | 2026-12-21 | 138.18 | Invesco S&P 500 High Beta ETF |
| SPLV | SPLV | 2026-12-21 | 74.58 | Invesco S&P 500 Low Volatility  |
| 800000 | ^HSI | 2026-12-21 | 22214.80 | HANG SENG INDEX |
| XLK | XLK | 2026-12-21 | 168.59 | State Street Technology Select  |
| VOX | VOX | 2026-12-21 | 195.49 | Vanguard Communication Services |
| XLY | XLY | 2026-12-21 | 117.54 | State Street Consumer Discretio |
| XLP | XLP | 2026-12-21 | 87.26 | State Street Consumer Staples S |
| XLV | XLV | 2026-12-21 | 178.06 | State Street Health Care Select |
| XLF | XLF | 2026-12-21 | 54.95 | State Street Financial Select S |
| XLI | XLI | 2026-12-21 | 166.75 | State Street Industrial Select  |
| XLE | XLE | 2026-12-21 | 60.55 | State Street Energy Select Sect |
| XLU | XLU | 2026-12-21 | 42.84 | State Street Utilities Select S |
| XLB | XLB | 2026-12-21 | 48.85 | State Street Materials Select S |
| VNQ | VNQ | 2026-12-21 | 95.44 | Vanguard Real Estate ETF |
| SMH | SMH | 2026-12-21 | 465.93 | VanEck Semiconductor ETF |
| DTCR | DTCR | 2026-12-21 | 25.06 | Global X Data Center & Digital  |
| DRAM | DRAM | 2026-12-21 | 42.06 | Roundhill Memory ETF |
| SKYY | SKYY | 2026-12-21 | 161.49 | First Trust Cloud Computing ETF |
| CIBR | CIBR | 2026-12-21 | 118.00 | First Trust NASDAQ Cybersecurit |
| XBI | XBI | 2026-12-21 | 158.12 | State Street SPDR S&P Biotech E |
| IHI | IHI | 2026-12-21 | 56.44 | iShares U.S. Medical Devices ET |
| KRE | KRE | 2026-12-21 | 60.70 | State Street SPDR S&P Regional  |
| XHB | XHB | 2026-12-21 | 94.93 | State Street SPDR S&P Homebuild |
| XRT | XRT | 2026-12-21 | 84.45 | State Street SPDR S&P Retail ET |
| ITA | ITA | 2026-12-21 | 74.67 | iShares U.S. Aerospace & Defens |
| IYT | IYT | 2026-12-21 | 78.81 | iShares U.S. Transportation ETF |
| XOP | XOP | 2026-12-21 | 160.49 | State Street SPDR S&P Oil & Gas |
| XME | XME | 2026-12-21 | 87.12 | State Street SPDR S&P Metals &  |
| TAN | TAN | 2026-12-21 | 38.69 | Invesco Solar ETF |
| URA | URA | 2026-12-21 | 30.26 | Global X Uranium ETF |
| GRID | GRID | 2026-12-21 | 160.06 | First Trust NASDAQ Clean Edge S |
| UFO | UFO | 2026-12-21 | 42.17 | Procure Space ETF |
| KWEB | KWEB | 2026-12-21 | 22.19 | KraneShares CSI China Internet  |
| GDX | GDX | 2026-12-21 | 76.47 | VanEck Gold Miners ETF |
| AMD | AMD | 2026-12-21 | 504.94 | Advanced Micro Devices, Inc. |
| INTC | INTC | 2026-12-21 | 59.20 | Intel Corporation |
| ARM | ARM | 2026-12-21 | 197.20 | Arm Holdings plc |
| QCOM | QCOM | 2026-12-21 | 165.15 | QUALCOMM Incorporated |
| AVGO | AVGO | 2026-12-21 | 399.79 | Broadcom Inc. |
| MRVL | MRVL | 2026-12-21 | 174.90 | Marvell Technology, Inc. |
| TSM | TSM | 2026-12-21 | 358.04 | Taiwan Semiconductor Manufactur |
| ASML | ASML | 2026-12-21 | 1408.56 | ASML Holding N.V. - New York Re |
| LRCX | LRCX | 2026-12-21 | 191.13 | Lam Research Corporation |
| ANET | ANET | 2026-12-21 | 230.67 | Arista Networks, Inc. |
| COHR | COHR | 2026-12-21 | 284.54 | Coherent Corp. |
| LITE | LITE | 2026-12-21 | 688.78 | Lumentum Holdings Inc. |
| STX | STX | 2026-12-21 | 611.68 | Seagate Technology Holdings PLC |
| WDC | WDC | 2026-12-21 | 366.45 | Western Digital Corporation |
| SNDK | SNDK | 2026-12-21 | 91.85 | Sandisk Corporation |
| SIMO | SIMO | 2026-12-21 | 162.01 | Silicon Motion Technology Corpo |
| NTAP | NTAP | 2026-12-21 | 198.40 | NetApp, Inc. |
| VRT | VRT | 2026-12-21 | 195.08 | Vertiv Holdings, LLC |
| DELL | DELL | 2026-12-21 | 355.68 | Dell Technologies Inc. |
| EQIX | EQIX | 2026-12-21 | 1055.02 | Equinix, Inc. |
| PLTR | PLTR | 2026-12-21 | 207.04 | Palantir Technologies Inc. |
| NOW | NOW | 2026-12-21 | 78.59 | ServiceNow, Inc. |
| CRM | CRM | 2026-12-21 | 155.35 | Salesforce, Inc. |
| SAP | SAP | 2026-12-21 | 201.15 | SAP  SE |
| ADBE | ADBE | 2026-12-21 | 202.61 | Adobe Inc. |
| INTU | INTU | 2026-12-21 | 276.47 | Intuit Inc. |
| WDAY | WDAY | 2026-12-21 | 165.43 | Workday, Inc. |
| SNOW | SNOW | 2026-12-21 | 296.92 | Snowflake Inc. |
| DDOG | DDOG | 2026-12-21 | 204.14 | Datadog, Inc. |
| MDB | MDB | 2026-12-21 | 277.38 | MongoDB, Inc. |
| CRWD | CRWD | 2026-12-21 | 256.12 | CrowdStrike Holdings, Inc. |
| PANW | PANW | 2026-12-21 | 493.26 | Palo Alto Networks, Inc. |
| ZS | ZS | 2026-12-21 | 286.19 | Zscaler, Inc. |
| NET | NET | 2026-12-21 | 398.00 | Cloudflare, Inc. |
| APP | APP | 2026-12-21 | 496.16 | Applovin Corporation |
| RDDT | RDDT | 2026-12-21 | 113.44 | Reddit, Inc. |
| DUOL | DUOL | 2026-12-21 | 177.41 | Duolingo, Inc. |
| SOUN | SOUN | 2026-12-21 | 2.83 | SoundHound AI, Inc. |
| PATH | PATH | 2026-12-21 | 9.11 | UiPath, Inc. |
| MSFT | MSFT | 2026-12-21 | 458.76 | Microsoft Corporation |
| AAPL | AAPL | 2026-12-21 | 342.01 | Apple Inc. |
| ORCL | ORCL | 2026-12-21 | 120.98 | Oracle Corporation |
| GOOGL | GOOGL | 2026-12-21 | 290.16 | Alphabet Inc. |
| META | META | 2026-12-21 | 722.49 | Meta Platforms, Inc. |
| NFLX | NFLX | 2026-12-21 | 63.07 | Netflix, Inc. |
| AMZN | AMZN | 2026-12-21 | 269.62 | Amazon.com, Inc. |
| TSLA | TSLA | 2026-12-21 | 391.54 | Tesla, Inc. |
| BKNG | BKNG | 2026-12-21 | 151.25 | Booking Holdings Inc. Common St |
| JPM | JPM | 2026-12-21 | 305.93 | JP Morgan Chase & Co. |
| GS | GS | 2026-12-21 | 820.70 | Goldman Sachs Group, Inc. (The) |
| V | V | 2026-12-21 | 432.70 | Visa Inc. |
| LLY | LLY | 2026-12-21 | 1314.47 | Eli Lilly and Company |
| UNH | UNH | 2026-12-21 | 348.73 | UnitedHealth Group Incorporated |
| ISRG | ISRG | 2026-12-21 | 429.90 | Intuitive Surgical, Inc. |
| GEV | GEV | 2026-12-21 | 822.17 | GE Vernova Inc. |
| ETN | ETN | 2026-12-21 | 337.04 | Eaton Corporation, PLC |
| PWR | PWR | 2026-12-21 | 662.64 | Quanta Services, Inc. |
| VST | VST | 2026-12-21 | 148.90 | Vistra Corp. |
| CEG | CEG | 2026-12-21 | 280.73 | Constellation Energy Corporatio |
| NEE | NEE | 2026-12-21 | 82.23 | NextEra Energy, Inc. |
| XOM | XOM | 2026-12-21 | 155.90 | ExxonMobil Holdings Corporation |
| COP | COP | 2026-12-21 | 132.37 | ConocoPhillips |
| OXY | OXY | 2026-12-21 | 50.98 | Occidental Petroleum Corporatio |
| COST | COST | 2026-12-21 | 1030.56 | Costco Wholesale Corporation |
| WMT | WMT | 2026-12-21 | 121.66 | Walmart Inc. |
| PG | PG | 2026-12-21 | 173.06 | Procter & Gamble Company (The) |
| LIN | LIN | 2026-12-21 | 500.50 | Linde plc |
| MP | MP | 2026-12-21 | 35.83 | MP Materials Corp. |
| FCX | FCX | 2026-12-21 | 51.53 | Freeport-McMoRan, Inc. |
| PLD | PLD | 2026-12-21 | 128.76 | Prologis, Inc. |
| DLR | DLR | 2026-12-21 | 172.42 | Digital Realty Trust, Inc. |
| AMAT | AMAT | 2026-12-21 | 317.75 | Applied Materials, Inc. |
| KLAC | KLAC | 2026-12-21 | 147.04 | KLA Corporation |
| TXN | TXN | 2026-12-21 | 299.03 | Texas Instruments Incorporated |
| ADI | ADI | 2026-12-21 | 368.22 | Analog Devices, Inc. |
| ON | ON | 2026-12-21 | 71.07 | ON Semiconductor Corporation |
| MCHP | MCHP | 2026-12-21 | 64.93 | Microchip Technology Incorporat |
| TER | TER | 2026-12-21 | 244.31 | Teradyne, Inc. |
| AMKR | AMKR | 2026-12-21 | 32.41 | Amkor Technology, Inc. |
| TSEM | TSEM | 2026-12-21 | 146.41 | Tower Semiconductor Ltd. |
| APH | APH | 2026-12-21 | 79.21 | Amphenol Corporation |
| GLW | GLW | 2026-12-21 | 110.73 | Corning Incorporated |
| CSCO | CSCO | 2026-12-21 | 131.50 | Cisco Systems, Inc. |
| BABA | BABA | 2026-12-21 | 84.72 | Alibaba Group Holding Limited |
| PDD | PDD | 2026-12-21 | 87.74 | PDD Holdings Inc. |
| SHOP | SHOP | 2026-12-21 | 173.65 | Shopify Inc. |
| UBER | UBER | 2026-12-21 | 60.42 | Uber Technologies, Inc. |
| MELI | MELI | 2026-12-21 | 1488.75 | MercadoLibre, Inc. |
| MA | MA | 2026-12-21 | 658.99 | Mastercard Incorporated |
| BAC | BAC | 2026-12-21 | 46.90 | Bank of America Corporation |
| BX | BX | 2026-12-21 | 115.61 | Blackstone Inc. |
| KKR | KKR | 2026-12-21 | 93.78 | KKR & Co. Inc. |
| POWL | POWL | 2026-12-21 | 168.35 | Powell Industries, Inc. |
| BE | BE | 2026-12-21 | 210.72 | Bloom Energy Corporation |
| FLNC | FLNC | 2026-12-21 | 6.61 | Fluence Energy, Inc. |
| CDNS | CDNS | 2026-12-21 | 322.41 | Cadence Design Systems, Inc. |
| SNPS | SNPS | 2026-12-21 | 472.57 | Synopsys, Inc. |
| NXPI | NXPI | 2026-12-21 | 272.35 | NXP Semiconductors N.V. |
| MPWR | MPWR | 2026-12-21 | 1532.54 | Monolithic Power Systems, Inc. |
| IBM | IBM | 2026-12-21 | 281.44 | International Business Machines |
| DIS | DIS | 2026-12-21 | 130.73 | Walt Disney Company (The) |
| SPOT | SPOT | 2026-12-21 | 611.14 | Spotify Technology S.A. |
| WFC | WFC | 2026-12-21 | 78.25 | Wells Fargo & Company |
| MS | MS | 2026-12-21 | 168.40 | Morgan Stanley |
| AXP | AXP | 2026-12-21 | 299.53 | American Express Company |
| BLK | BLK | 2026-12-21 | 1117.80 | BlackRock, Inc. |
| SCHW | SCHW | 2026-12-21 | 94.04 | Charles Schwab Corporation (The |
| BRK.B | BRK-B | 2026-12-21 | 577.74 | Berkshire Hathaway Inc. New |
| ABT | ABT | 2026-12-21 | 105.55 | Abbott Laboratories |
| TT | TT | 2026-12-21 | 395.77 | Trane Technologies plc |
| CRDO | CRDO | 2026-12-21 | 100.83 | Credo Technology Group Holding  |
| ALAB | ALAB | 2026-12-21 | 224.49 | Astera Labs, Inc. |
| AAOI | AAOI | 2026-12-21 | 34.40 | Applied Optoelectronics, Inc. |
| FN | FN | 2026-12-21 | 375.00 | Fabrinet |
| CIEN | CIEN | 2026-12-21 | 293.56 | Ciena Corporation |
| LPTH | LPTH | 2026-12-21 | 7.52 | LightPath Technologies, Inc. |
| AXTI | AXTI | 2026-12-21 | 40.70 | AXT Inc |
| CRWV | CRWV | 2026-12-21 | 54.86 | CoreWeave, Inc. |
| NBIS | NBIS | 2026-12-21 | 99.37 | Nebius Group N.V. |
| SMCI | SMCI | 2026-12-21 | 26.45 | Super Micro Computer, Inc. |
| IREN | IREN | 2026-12-21 | 13.50 | IREN LIMITED |
| CIFR | CIFR | 2026-12-21 | 7.35 | Cipher Digital Inc. |
| WULF | WULF | 2026-12-21 | 10.38 | TeraWulf Inc. |
| CORZ | CORZ | 2026-12-21 | 11.32 | Core Scientific, Inc. |
| APLD | APLD | 2026-12-21 | 11.38 | Applied Digital Corporation |
| OKLO | OKLO | 2026-12-21 | 21.88 | Oklo Inc. |
| SMR | SMR | 2026-12-21 | 3.01 | NuScale Power Corporation |
| IONQ | IONQ | 2026-12-21 | 36.23 | IonQ, Inc. |
| COIN | COIN | 2026-12-21 | 96.83 | Coinbase Global, Inc. |
| HOOD | HOOD | 2026-12-21 | 75.05 | Robinhood Markets, Inc. |
| MSTR | MSTR | 2026-12-21 | 57.98 | Strategy Inc |
| SOFI | SOFI | 2026-12-21 | 13.06 | SoFi Technologies, Inc. |
| HIMS | HIMS | 2026-12-21 | 13.50 | Hims & Hers Health, Inc. |
| RKLB | RKLB | 2026-12-21 | 61.12 | Rocket Lab Corporation |
| ASTS | ASTS | 2026-12-21 | 32.83 | AST SpaceMobile, Inc. |
| WYFI | WYFI | 2026-12-21 | 9.89 | WhiteFiber, Inc. |
| AMPG | AMPG | 2026-12-21 | 1.88 | Amplitech Group, Inc. |
| SOXS | SOXS | 2026-12-21 | 33.15 | Direxion Daily Semiconductor Be |
| NVDU | NVDU | 2026-12-21 | 46.57 | Direxion Daily NVDA Bull 2X ETF |
| NVDS | NVDS | 2026-12-21 | 24.86 | Tradr 1.5X Short NVDA Daily ETF |
| 00700 | 0700.HK | 2026-12-22 | 344.60 | TENCENT |
| 002594 | 002594.SZ | 2026-12-22 | 74.66 | BYD |
| 601127 | 601127.SS | 2026-12-22 | 40.88 | SERES GROUP CO LTD |
| 688256 | 688256.SS | 2026-12-22 | 900.00 | CAMBRICON TECHNOLOGIES CORPORAT |
| 8035 | 8035.T | 2026-12-22 | 8270.00 | TOKYO ELECTRON |
| 285A | 285A.T | 2026-12-22 | 9150.00 | KIOXIA HOLDINGS CORPORATION |
| 7203 | 7203.T | 2026-12-22 | 3573.00 | TOYOTA MOTOR CORP |

(Yahoo `firstTradeDate` is unreliable for some tickers, so first dates are taken from the stored bars below.)

### T2 — backfill (`quant data update-prices --config <core_symbols: []> --symbols <202 generated symbols>`)

Report `price-update-445b1ee9-284c-4482-b4f9-23523dd86d8e`: status DEGRADED (warnings only), provider_calls **5** (budget 500), requested 202, updated 60, up to date 137, unchanged 5, failed 0, empty 0, rows written 60,732. 42 of the 202 symbols were new; first/last stored bar (bootstrap_start 2021-01-01):

| symbol | first | last | sessions |
|---|---|---|---|
| 002594.SZ | 2021-01-04 | 2026-12-22 | 1397 |
| 0700.HK | 2021-01-04 | 2026-12-22 | 1429 |
| 285A.T | 2024-12-18 | 2026-12-22 | 469 |
| 601127.SS | 2021-01-04 | 2026-12-22 | 1397 |
| 688256.SS | 2021-01-04 | 2026-12-22 | 1397 |
| 7203.T | 2021-01-04 | 2026-12-22 | 1407 |
| 8035.T | 2021-01-04 | 2026-12-22 | 1406 |
| CIBR | 2021-01-04 | 2026-12-21 | 1499 |
| GDX | 2021-01-04 | 2026-12-21 | 1499 |
| GRID | 2021-01-04 | 2026-12-21 | 1499 |
| HYG | 2021-01-04 | 2026-12-21 | 1498 |
| IEF | 2021-01-04 | 2026-12-21 | 1499 |
| IHI | 2021-01-04 | 2026-12-21 | 1499 |
| IONQ | 2021-01-04 | 2026-12-21 | 1499 |
| ITA | 2021-01-04 | 2026-12-21 | 1499 |
| IWD | 2021-01-04 | 2026-12-21 | 1499 |
| IWF | 2021-01-04 | 2026-12-21 | 1499 |
| IYT | 2021-01-04 | 2026-12-21 | 1499 |
| KRE | 2021-01-04 | 2026-12-21 | 1498 |
| KWEB | 2021-01-04 | 2026-12-21 | 1499 |
| NVDS | 2022-07-14 | 2026-12-21 | 1115 |
| NVDU | 2023-09-13 | 2026-12-21 | 822 |
| RSP | 2021-01-04 | 2026-12-21 | 1499 |
| SKYY | 2021-01-04 | 2026-12-21 | 1499 |
| SOXL | 2021-01-04 | 2026-12-21 | 1499 |
| SOXS | 2021-01-04 | 2026-12-21 | 1499 |
| SPHB | 2021-01-04 | 2026-12-21 | 1499 |
| SPLV | 2021-01-04 | 2026-12-21 | 1499 |
| TAN | 2021-01-04 | 2026-12-21 | 1499 |
| UFO | 2021-01-04 | 2026-12-21 | 1499 |
| URA | 2021-01-04 | 2026-12-21 | 1499 |
| XHB | 2021-01-04 | 2026-12-21 | 1499 |
| XME | 2021-01-04 | 2026-12-21 | 1499 |
| XOP | 2021-01-04 | 2026-12-21 | 1499 |
| XRT | 2021-01-04 | 2026-12-21 | 1499 |
| ^HSI | 2021-01-04 | 2026-12-21 | 1428 |
| ^KS11 | 2021-01-04 | 2026-12-21 | 1413 |
| ^N225 | 2021-01-04 | 2026-12-21 | 1406 |
| ^RUT | 2021-01-04 | 2026-12-21 | 1499 |
| ^SOX | 2021-01-04 | 2026-12-21 | 1499 |
| ^TNX | 2021-01-04 | 2026-12-21 | 1499 |
| ^VIX3M | 2021-01-04 | 2026-12-21 | 1499 |

New US symbols end 2026-12-21: their 2026-12-22 bar was dropped by OHLCV validation (`dropped_invalid_rows:1`); the next daily run refetches it.

### T4 — retirement, active members on 2026-12-22 (before → after)

| file | before | after | retired | minimum_size |
|---|---|---|---|---|
| ai_watchlist | 85 | 58 | 27 (HPE kept, D1) | 70 → 58 |
| ai_satellite_watchlist | 65 | 44 | 21 (MXL, NVTS kept, D1) | 40 (unchanged) |
| internet_platform_watchlist | 27 | 14 | 13 | 20 → 14 |
| hedge_overlay | 43 | 37 | 6 | 20 (unchanged) |
| space_satellite_watchlist | 8 | 2 | 6 | 5 → 2 |
| power_energy_satellite | 3 | 0 | 3 | 3 (unchanged: schema needs ≥ 1; file left the digest) |
| crypto_compute_watchlist | 9 | 8 | 1 | 5 (unchanged) |

Total 77 retired. Active count on 2026-12-01 is unchanged in every file (tested). `retired_reason` added to the member schema as an optional field.


### Fix round (code-review findings, 2026-12-23)

**Refetch of the 22 mask-cut symbols: BLOCKED, not done.** Exact list (insufficient_history because 126 bars 2025-10-28..2026-04-29 carry legacy `is_stale`): AAOI ALAB APLD ARM ASML AXTI BABA CRDO LPTH MELI MSTR NBIS PDD RDDT RKLB SAP SHOP SOFI SOUN SPOT TSEM TSM (DRAM is genuinely short, not in the list). `update-prices --full-refresh` on them, core symbols disabled: report `price-update-5b022ea7-2ea8-4beb-a4a4-7eb995df03d3`, provider_calls 8, rows_written 0. `_apply_write_rules` skips bars whose OHLC is within tolerance of the stored bar, so the unchanged bars never supersede the stale-flagged ones; the only way to clear them is an append of re-flagged records, which needs a new code path (decision for the user).

After the fixes (continuity check, ok needs `high_close_252`): `quant decision watchlist` counts ok 179, insufficient_history 33, no_mapping 21, stale 0, no_data 0. TSM / ASML still have null ma200 and dist_high_252_pct.

Smoke: live `quant data update-daily --manual-news` returned BLOCKED (`live_pipeline_requires_current_completed_session_before_next_open`), so `--replay --manual-news` was run: DEGRADED (market_context only), watchlist_report ok, provider_calls 0 (no acquisition).
