# Conservative right-side system: trend first, exits first, then sectors and stocks

Status: v3.1 (2026-12-19), **approved by the user 2026-12-25** with D1-D4 as written. This version folds in the v3 cross-review (Sonnet, effort high,
2026-12-12; 30 findings), the display and options decisions of 2026-12-12, and a code-vs-plan
check of 2026-12-19, and the v3.1 cross-review (gpt-6.1-sol, 2026-12-19, two rounds; 9 + 3
findings, all absorbed). Finding numbers `[#n]` refer to the v3 review. The R0,
R1.1 / R1.2 and B1 / B3 / B5 code is merged. **Checkpoint R0 is done; Checkpoint R1 failed
(2026-12-25), so Track A is stopped.** The standalone gate check also failed
([amendment](2026-12-25-gate-check.md)).
Predecessor: `2026-12-03-right-side-structure.md`
(trend_pullback FAIL, levels FAIL, panic re-entry reference-only).

## Why

1. Single-symbol entry rules (dip, pullback, panic) with fixed holds produced no robust edge. The
   user's own experience agrees: Apr–Jun 2026 almost any entry won, after Oct 2026 almost any entry
   lost. **The market / sector trend state dominates entry rules**, so the system is built around
   trend judgment. Trend following's documented benefit is lower drawdown, not large excess return.
2. The user's real loss (MU 2026: bought March, did not sell at the June and October highs, cut in
   November) was an **exit** failure. `decision/positions.py` applies buy_the_dip fixed stop /
   target / time exits (`holding_sessions: 5`, `configs/strategy/buy_the_dip.yaml:14`) to every
   position; there is no profit protection.
3. Sector rotation exists only as a diagnostic (`decision/rotation.py`, `decision/hierarchy.py`).

## User decisions (2026-12-12)

- Flexible holding period; let winners run, protect open profit.
- Sector ETFs first; stocks only after the ETF layer passes. Semiconductors are the main focus;
  other sectors are included, **top companies only**.
- Signal-only reporting per signal; no capital simulation or position limits.
- Trend judgment matters most. In a down trend: cash by default; **SOXL / SOXS only short-term,
  with a stop at entry, after the trend is confirmed**. No rebound catching inside a down trend.
- **Rules only.** LightGBM / ridge stay in the repo, disabled (`resolve_daily_ranking` defaults to
  `DISABLED`), unmaintained. Reconsider only after R2 and R3 pass and ≥ 6 months of forward
  signals, as an R3 rank / veto variant, through a plan amendment.
- Events and macro: a script builds the calendar; Claude (subscription, via a skill) writes the
  impact analysis; both appear in the existing Streamlit dashboard. Claude output is commentary
  only.
- Sentiment: price-derived indicators may enter rules after testing; survey indicators are display
  only.

## Defaults chosen in v3.1 (approved 2026-12-25)

- D1 Sector ETF set (12) = the routing map `configs/strategy/sector_signal_map.yaml`: SOXX, XLK,
  VOX, XLY, XLP, XLV, XLF, XLI, XLE, XLU, XLB, VNQ. Reason: XLC (2018-06) and XLRE (2015-10) do not
  cover dev; VOX / VNQ do. XLC / XLRE stay in `prices.yaml` for display only. [#27]
- D2 The buy_the_dip-like control is `hold_5` (matches live `holding_sessions: 5`); `hold_20` is
  dropped. [#2]
- D3 The basket B end-2010 market-cap check is dropped: no reliable free point-in-time source.
  Basket B stays the deciding basket, labelled "2010 leaders, hand-selected, unverified". [#28]
- D4 AAII is members-only: manual import only, or omitted when not imported. [#21]

## Two tracks

- **Track A — strategy research** (R0 → R1 → R2 → R3 → holdout → R4). Sequential, stops at every
  checkpoint.
- **Track B — information layer** (B1 macro and events data, B2 Claude event brief, B3 sentiment
  board, B4 inbox, B5 options snapshots). Display and forward logging only; **never feeds a rule,
  gate, or backtest**. May start after R0 and run between Track A checkpoints.

Development device split: code and unit tests run on the development machine without data.
Backfill, snapshot, and every research run happen on the device holding research data; their
results are pasted back into this plan.

## Evaluation discipline (Track A, every phase)

- **Dev / holdout with embargo.** Hard maximum hold 252 sessions. Dev entries 2010-03-01 ..
  2019-12-31. Every dev run stops reading bars after **2020-12-31**: a dev trade still open then
  is force-closed at the 2020-12-31 close and flagged `forced_dev_end`. Holdout entries
  2021-01-01 .. latest; trades open at the data end are marked to market and flagged `open`. 2020
  entries are used by neither. A trade belongs to the period of its entry fill. [#9]
- **Truncation test** (every phase): dev results are byte-identical when all bars after
  2020-12-31 are deleted from the input. [#9]
- **Holdout once, at the end**, on the frozen system after Checkpoint R3 (or R2 if R3 is not
  reached). 2021+ was partly seen (panic report, the MU loss), so the holdout is weak evidence;
  forward observation (R4) is the final judge. The R1.3 MU illustration reads the journal, is
  display only, and does not count as holdout use.
- **Dev limits.** 2010-2019 holds ~4 stress episodes; every report lists 2011-07..10,
  2015-08..2016-02, 2018-10..12 separately. Down-trend rules (R2b) cannot be validated on dev.
- **Episode robustness** (R1, R2 pass criteria): the sign of each pass comparison must not
  reverse when any single listed episode is removed from the dev sample. Removal is defined on
  daily returns: the episode's sessions are dropped from both the system and the comparator daily
  return series, the remaining returns are chained, and CAGR / max DD / MAR are recomputed.
  Per-trade statistics are not part of this test. [#10]
- **Pre-registered candidates only.** Anything outside the lists below needs a plan amendment.
- **Multiplicity** (deciding dev comparisons, stated up front) [#6]: R1 4 exit rules × 2
  populations = 8; R2 gate checks 3 timing systems (SPY, QQQ, SOXX) × 2 sub-periods × gate
  variants tested (1-2) = 6-12; R2 rotation 2 gates × 2 exit variants = 4, plus the gate +
  equal-weight fallback = 1; R3 1 pre-named default (other ranking and setup combinations are
  descriptive). Total: 20-26, depending on whether G2 is kept at Checkpoint R0. Reports print the
  actual number.
- **Ties.** One threshold everywhere: MAR within **0.05** of the best is a tie; the simpler
  candidate wins. [#26]
- **Benchmarks:** buy-and-hold of the comparator over the same window (entry fill to exit fill):
  SPY for ETFs; for stocks also QQQ and the stock's own sector ETF.
- **Uncertainty** [#12]: `backtest/levels_validation.bootstrap_diff` resamples calendar-month
  blocks and computes a ratio of sums (trade-weighted mean). Add a `by_quarter` block-key helper
  next to `by_month` and key every Track A call by **entry calendar quarter**. 95% interval, seed
  20261212, 5000 draws. Overlapping trades make intervals too narrow; every report prints the
  number of quarters and the mean overlap (concurrent open trades). Medians reported alongside.
- **Data limits:** provider-adjusted prices (`auto_adjust=True`), inferred `available_at_utc` in
  the research snapshot, hindsight-selected baskets. Results are optimistic. Research snapshot: the
  new R0 snapshot (`critical_gap_policy=block_session`), frozen before any R1 run.
- **Timing fields:** each trade row carries `signal_session`, `earliest_order_session`,
  `fill_session`, `exit_signal_session`, `exit_fill_session`, `snapshot_run_id`. Decide on the
  close of t, fill at the open of t+1 with `buy_fill` / `sell_fill` slippage. **All Track A stops
  and trails are judged on the close and filled at the next open**; a gap through the level fills
  at that open. [#29]
- **Code placement:** rules in `strategy/`, features in `features/`, shared by scan and backtest.
  New modules: `strategy/trend_entry.py` (E1), `strategy/exits.py`, `strategy/trend_gate.py`,
  `strategy/sector_rotation.py` (not `rotation.py`, to avoid `decision/rotation.py`),
  `strategy/leveraged_semis.py`. The live scan calls the same functions, including the 252-session
  cap. [#13]
- **Every phase** ships unit tests on hand-built bars, a future-shuffle test (decisions at t
  unchanged when bars after t are permuted), the truncation test, and an integration smoke test in
  `tests/integration/` covering **fixture bars → Parquet → DuckDB view → features → rule → JSON**
  (AGENTS.md). Track B smoke tests cover raw Parquet → DuckDB view → JSON / dashboard payload.
  `ruff check` only; never `ruff format`. [#22]

## Phase R0 — Foundations (no research results)

Status 2026-12-25: R0.1-R0.6, R1.1 / R1.2 and B1 / B3 / B5 code and unit tests are merged from
`copilot/rotation-r0`. Checkpoint R0 is done (result below).

R0.1 Layer boundaries (done). `tests/unit/test_layer_boundaries.py` uses a per-layer ban map:
`strategy` and `features` must not import `decision`; `ingestion` may not import `strategy` /
`decision`.

R0.2 Data (done 2026-12-25). Fetched through the existing Yahoo path (no new provider):
`SOXL`, `SOXS`, `^VIX3M`, `HYG`, `IEF`, `SOXX`, `VOX`, `VNQ` (D1). They are `group: market` or
theme `proxies` in `configs/reports/daily_digest.yaml`, **not** `default_symbols` in
`configs/sources/prices.yaml`. `rotation_leaders.yaml` members are Futu watchlist rows and are
fetched with them. Do not change the live `bootstrap_start: 2021-01-01`; backfill with
`quant data update-prices --symbols '<list>' --backfill-start 2009-01-01` on the data device.
Cash earns 0% in every study (SGOV starts 2020, so it is display only).
Adjustment seams [#16]: `ingestion/prices.py` leaves dividend-adjustment seams unrepaired, and
`PriceUpdateService._apply_write_rules` (`prices.py:344-377`) keeps old raw values when a refetch
differs by ≤ 2% even under `full_refresh`, so refetching does not remove seams from the raw layer.
For the research snapshot, every gate and ranking symbol (SPY, QQQ, the 12 ETFs, HYG, IEF, ^VIX,
^VIX3M, SOXL, SOXS) is fetched over its full history in one run. **Seam sensitivity check**
(Checkpoint R0, data device): compute R0.3 features and both gates' raw conditions once from the
raw layer (as the live scan reads it) and once from a fresh one-run full fetch; report the
maximum absolute difference per feature and the number of sessions where **any rule input**
differs: raw gate conditions (both gates, G1 and G2 terms), `composite_rank` ≤ 3 membership,
sign of `composite_rank_change20`, `composite_rank` > 6, `absolute_filter`, close > MA50, and
breadth ≥ 50%. Zero differing sessions → live code reads the raw layer. Any differing session →
R4 gate and rotation code is blocked until an amendment defines the live input path. No change to raw write
rules in this plan.
**Data gate** (part of Checkpoint R0, before any R1 run) [#15]: per new symbol, first date,
zero-OHLC share from `price_quality_mask`, and SOXL / SOXS split check (adjusted close continuous
across each known split date, |1-day return| < 50% at the split). If `^VIX3M` starts after
2010-03-01, G2 is dropped and only G1 is tested. Fixture tests for the backfill path use fixed
recorded bars.

R0.3 Features (`features/`, shared):
- `technical.py` (done): `ma200_slope20`, `high_close_252`, `high_close_50_prior`.
- `features/relative_strength.py` (done: `return63`, `return126`, `rank63`, `rank126`,
  `absolute_filter`, `breadth`). Also done, frozen:
  - `composite_score` = mean of `rank63` and `rank126` (rank 1 = strongest);
    `composite_rank` = rank of `composite_score`, ties broken by higher `return126`, then by
    symbol order in D1.
  - `composite_rank_change20` = `composite_rank` now − `composite_rank` 20 sessions earlier
    (negative = improving).
  - Breadth uses the 11 ETFs other than SOXX (SOXX ⊂ XLK). Ranks use all 12.
  - Missing-data policy: missing bars are never filled; if any member lacks a bar or a full window
    at session t, every cross-sectional metric at t is unavailable (no shrinking denominator); a
    gate or rule reading an unavailable metric treats it as condition not met.
  - Quality policy: a bar that fails `price_quality_mask` (stale, zero OHLC, or other quality
    flag) counts as missing for every R0.3 feature. `relative_strength.py` and `risk_appetite.py`
    (which today drop quality metadata) are changed to apply the mask before computing; test: a
    stale member row makes the cross-sectional metric unavailable.
- `features/risk_appetite.py` (done): `vix_term` = ^VIX / ^VIX3M, `credit_ratio` = HYG / IEF,
  `credit_ratio_ma50` over 50 consecutive valid ratios; matching sessions only, no forward fill.
- `vol_ma20` stays in `features/structure.py`. Swing highs for R2b use `pivot_columns` computed
  once over the whole history; a pivot dated t−L is usable from session t only. `confirmed_pivots`
  is not used by Track A. Test: pivot not visible before t. [#14]
- `configs/strategy/rotation.yaml` (done): the D1 list, breadth members, benchmark (SPY), and
  the frozen parameters of this plan, with a `version`. Features and rules read it; tests pin it.

R0.4 Journal strategy tag (done). Nullable `strategy` column on `fills_manual` and `paper_fills`,
added via `PRAGMA table_info` check and `ALTER TABLE` [#17]; `OpenPosition.strategy`;
`journal add-fill --strategy`. Untagged BUY with `signal_id` → `unknown`; without → `manual`;
different BUY labels while open → `mixed` until flat. Reopening from flat resets signal, stop,
target, and strategy. Exit routing unchanged in R0. [#1]

R0.5 Forward signal log (done, SQLite operational state) [#3]. New append-only table
`signal_log`: `log_id` (uuid5 of strategy, symbol, signal_kind, event_code, signal_session,
rule_version), `strategy`, `symbol`, `signal_kind` (entry / exit / gate_change / alert),
`event_code` (e.g. exit reason, alert type, gate name and new state), `signal_session`,
`available_at_utc`, `earliest_order_session`, `gate_market`, `gate_semis`, `snapshot_run_id` or
`data_cutoff_utc`, `rule_version`, `payload_json`, `created_at_utc`. Insert-or-ignore on
`log_id`; no update or delete API. Tests: idempotent insert, append-only, round trip, an `exit`
and an `alert` for the same symbol and session both kept. Writers come in R4.

R0.6 Universe files (done).
- `backtest_core.yaml` baskets unchanged (A optimistic, B decides); B label per D3.
- Live list `configs/universe/rotation_leaders.yaml` (filled 2026-12-23, review_date 2026-12-22):
  `leaders: {<sector>: [{symbol, review_date}, ...]}`. Each listed sector has **exactly** 8 names
  (`semiconductors`) or 3 (any other). Loading fails on a wrong count, a sector not in
  `sector_signal_map.yaml`, a repeat within or across sectors, or a symbol without a Yahoo-mapped
  Futu row. A `review_date` 120 or more days old is shown as a warning on the watchlist page.
  Reviewed quarterly by hand. Readers: the R4 scan, a display badge and the review warning on the
  watchlist report (`decision/watchlist.py`), and `quant options snapshot` (semiconductor names);
  never backtests or models (enforced in `tests/unit/test_layer_boundaries.py`).

**Checkpoint R0:** snapshot ID, data gate table (first date, zero-OHLC share, split check per new
symbol), G2 kept or dropped, seam sensitivity result.

**Checkpoint R0 result (2026-12-25; data ready for R1, live input path blocked):**
([execution plan](2026-12-25-r0-data-checkpoint.md); full report in `data/reports/data_gate/<id>/`)
- Snapshot `5ec6e4a2-881a-48d9-a28a-39d4bfe95b8f`: 73 symbols, 2009-01-02..2026-12-23, 328,136 rows, adapter-6.
  It ends one session early because Yahoo returned zero open/high/low for ^VIX on 2026-12-24.
- Data gate: no missing session and no bad bar in any symbol. New symbols: HYG, IEF, ^VIX3M, SOXX,
  VOX, VNQ start 2009-01-02; SOXL, SOXS start 2010-03-11 (inception). Zero-OHLC share 0.
- Splits: SOXL 2 and SOXS 10 recorded, all continuous (|1-day return| < 50%). SOXS 2011-02-24 and
  2013-08-20 come from Yahoo only, not checked against an issuer notice.
- **G2 is kept** (^VIX3M starts before 2010-03-01).
- Dev availability of ranks, rank change, breadth, G1 and G2: 100% of sessions. Before adapter-6 it
  was 34% for ranks: float rounding (~1e-16) made the adapter drop valid bars.
- Seam: 2,208 sessions differ in some rule input, 112 of them by value (52 in 2021, 60 in 2026, 36
  of the last 60 sessions), the rest because old raw bars are missing (2009-2019). Largest
  `return126` gap 1.8 pp (XLP, 2026-12-23). **R4 gate and rotation code stays blocked until an
  amendment defines the live input path.** R1 / R2 research reads the snapshot and is unaffected.

## Phase R1 — Exit rules (highest value, independent of entry edge)

Status 2026-12-25: R1.1 and R1.2 done, Checkpoint R1 **FAIL** (result below). R1.3 and R1.4 are not
started.

R1.1 `strategy/exits.py`, pure functions, close-based, `atr20`. Candidates (4 + 2 controls):
- `chandelier_3`, `chandelier_4`: exit when close < highest close since entry − k × current atr20.
- `ma50_break`: close < MA50 on 2 consecutive sessions.
- `profit_lock`: R = 2 × atr20 at the signal session; initial stop = entry fill − R; highest close
  ≥ entry fill + 2R → stop = max(stop, entry fill); ≥ entry fill + 4R → stop = max(stop,
  chandelier k=3). [#29]
- Controls `hold_252`, `hold_5` (D2). Every rule also exits at 252 sessions.
- **Signal session** of a position = the exchange session before its first-fill session (in
  backtests this equals the E1 signal session; live it is derived the same way for every
  position, manual included). R and every "at the signal session" value use that session's bars.
- **Common contract** (used by backtest and R1.4 alike): features (`atr20`, MA50, …) are
  computed by the `features/` functions over the symbol's full available history up to t (never
  over a slice starting at entry, since ATR and MAs need warm-up). Each rule is a pure function of
  the position's entry fill, signal session, and that feature frame, returning at t
  `exit: bool`, `reason`, and `stop_level: float | None` (the close-judged price level, or `None`
  for rules without one: `ma50_break`, `hold_*`). [#13]
Per trade: reason, MFE (highest close since entry / entry fill − 1), realized return, giveback =
(MFE − realized) / MFE when MFE > 0; MFE ≤ 0 trades counted separately.
These exits are independent of the existing `signal_outcomes.simulate_trade` trail (`trail_atr`
× atr14, used by trend_pullback); trend_pullback is not changed, and reports name both. [#13]

R1.2 `strategy/trend_entry.py` + `backtest/exit_study.py` + `quant backtest exit-study`.
Per-symbol in/out system. **E1 state** at t = close > MA50 and `ma50_slope20` > 0. Enter at the
t+1 open when E1 state is true at t, the symbol is flat, and at least **5 sessions** have passed
since the last exit fill (cooldown, identical for every exit rule). [#4] Exit by rule. Metrics:
CAGR, max DD, MAR, time in market, round trips, MFE / giveback table, per-episode table.
Populations reported separately: ETFs (D1 12 + SPY + QQQ), basket B, basket A (never decides).
Semiconductors (SOXX + semis members) shown as a separate descriptive table.

Pass (dev), on **ETFs and on basket B separately** [#5]:
1. median over symbols of (rule max DD / buy-and-hold max DD) ≤ 0.75;
2. median CAGR shortfall vs buy-and-hold ≤ 2.0 pp / year;
3. median MAR ≥ median MAR of E1 + `hold_252` (so the exit, not E1, earns the credit);
4. episode robustness holds.
Symbols with < 3 dev round trips are excluded from the medians and listed; a population with
< 80% eligible symbols fails. Selection among passers: highest mean of the two populations'
median MAR; ties per discipline, simpler wins (`ma50_break` > `chandelier_4` > `chandelier_3` >
`profit_lock`). E2 (historical buy_the_dip / trend_pullback signals) reported only.

R1.3 MU 2026 illustration (see discipline). Printed after the selection is recorded.

**Checkpoint R1:** table + chosen rule. If none pass: stop Track A, positions keep today's exits,
report; Track B may continue. [#24]

**Checkpoint R1 result (2026-12-25): FAIL, no rule passes. Track A stops.**
Snapshot `5ec6e4a2-881a-48d9-a28a-39d4bfe95b8f`, unchanged criteria and parameters, first and only run; report in
`data/reports/exit_study/<id>/`. An independent re-implementation (no project imports) gives the
same table.

| Population | Rule | max DD ratio (≤ 0.75) | CAGR shortfall pp (≤ 2.0) | MAR | E1 + hold_252 MAR | Episodes |
|---|---|---|---|---|---|---|
| ETFs 14/14 | chandelier_3 | 0.672 | 9.88 | 0.157 | 0.358 | robust |
| | chandelier_4 | 0.679 | 9.07 | 0.212 | 0.358 | robust |
| | ma50_break | 0.755 | 12.02 | 0.097 | 0.358 | not robust |
| | profit_lock | 0.763 | 9.65 | 0.150 | 0.358 | not robust |
| Basket B 25/25 | chandelier_3 | 0.663 | 5.90 | 0.064 | 0.192 | robust |
| | chandelier_4 | 0.627 | 6.67 | 0.096 | 0.192 | robust |
| | ma50_break | 0.631 | 6.96 | 0.057 | 0.192 | robust |
| | profit_lock | 0.678 | 5.01 | 0.073 | 0.192 | robust |

- Most rules cut drawdown by about a third but cost 5-12 pp of return a year; every rule has a lower
  MAR than simply holding 252 sessions. No rule is near the return or MAR criterion.
- The `hold_5` control (the horizon of today's time exit) is the worst: median CAGR below 0 in both
  populations. This is with E1 entries, so it does not judge buy_the_dip itself.
- Limits: 2010-2020 was mostly a rising market, cash earns 0%, the system waits for E1 to re-enter,
  and the baskets were picked with hindsight.
- Consequences: R1.3, R1.4, R2, R2b, R3 and R4 are not started. The trailing exit for `unknown` /
  `manual` / `mixed` positions is not enabled. No parameter is retuned on this sample.
  (Revised 2026-12-27 by the user, see [step 10](2026-12-26-entry-and-exit-assistant.md): these
  positions get a 3 × ATR14 ratcheted trail, max 60 sessions. The R1 verdict is unchanged.)

R1.4 (after R1 passes) `decision/positions.py`:
- `strategy == buy_the_dip` positions keep today's exits unchanged (low / high touch, 5-session
  time exit). Every other position (`unknown`, `manual`, `mixed`, new strategies) gets the chosen
  trail rule and the 252-session cap; the fixed target and time exit are dropped for them.
- Trail rules are close-based, unlike today's low / high touch; this difference is intended and
  shown in the output.
- `_load_daily_bars` loads only the `as_of` bar; trail positions load the symbol's full history
  up to `as_of` (cutoff-respecting) and compute features with the same functions as the backtest.
  Test: identical bars from the signal session on, different earlier history → different
  `profit_lock` R and different decision.
- Entry = average entry price; trail base and MFE = highest close since the first-fill session.
  R1.4 calls the R1.1 rule function unchanged (entry = average entry, signal session as defined
  in R1.1). A manual `stop_price` is kept: `EXIT_TRAIL` when the rule returns `exit`, or close <
  manual stop; the displayed stop = max(manual stop, `stop_level`) when `stop_level` exists, else
  the manual stop. Test: `ma50_break` one close below MA50 does not exit; two do.
- New actions `PROTECT_PROFIT` (trail above entry) and `EXIT_TRAIL` (trail hit on the close),
  both added to `ACTION_REQUIRED` (`decision/positions.py:22`). [#17] Workbench and Telegram show
  gain, MFE, trail level, distance to trail per position.
- Tests: give-back path, no-MFE path, multi-fill position, manual stop above trail, buy_the_dip
  position unchanged, `mixed` position gets the trail.

## Phase R2 — Trend gates + sector ETF rotation

**Gate check result (2026-12-25, user-approved amendment after R1): FAIL** for `index_timing` (SPY,
QQQ) and `soxx_timing`; see [2026-12-25-gate-check](2026-12-25-gate-check.md).

R2.1 `strategy/trend_gate.py`. Raw conditions:
- **Market gate (SPY):** UP raw = close > MA200 and `ma200_slope20` > 0 and breadth ≥ 50%.
  DOWN raw = close < MA200 and `ma200_slope20` < 0 and breadth < 50%. Otherwise UNCLEAR raw.
- **Semis gate (SOXX):** UP raw = close > MA200 and `ma200_slope20` > 0 and close > MA50.
  DOWN raw = close < MA200 and `ma200_slope20` < 0 and close < MA50. Otherwise UNCLEAR raw.
- Gate variants (multiplicity 2): **G1** = price only, as above; **G2** = G1 where UP raw also
  requires `credit_ratio` > `credit_ratio_ma50`, and DOWN raw is also met when price says UNCLEAR
  but `vix_term` > 1 on ≥ 3 of the last 5 sessions and `credit_ratio` < `credit_ratio_ma50`. G2 is
  chosen only if its R2 aggregate MAR beats G1 by > 0.05; otherwise G1.

State machine [#7] (same for both gates):

| Current | Raw input | Next |
|---|---|---|
| (start) | first session with all inputs available | UNCLEAR, counter 0 |
| S | raw = S | S, counter reset |
| S | raw = T ≠ S, T held for fewer than 5 consecutive sessions | S |
| S | raw = T ≠ S, T held for 5 consecutive sessions | T (any S → T, including UP → DOWN directly) |
| S | raw changes to U before 5 sessions | S; counting restarts for U |
| S | inputs unavailable at t | S; counter reset to 0 (a gap breaks a run) |

The gate runs from the snapshot start; dev / holdout only masks entries. Unit test per row, plus
UP → DOWN direct, broken run, and gap. The gate output at t also carries `inputs_available`:
every input symbol of that gate (SPY and breadth members; SOXX; plus HYG, IEF, ^VIX, ^VIX3M for
G2) has a bar at t that passes `price_quality_mask`, and every derived input is available. **Any entry at t requires the gate state UP and
`inputs_available` true at t**; a held state over a gap never permits an entry (AGENTS.md: a
missing or stale critical price blocks recommendations). Tests: UP state, SPY bar missing at t,
ETF conditions met → no entry; UP state, SOXX bar present but `is_stale` → no SOXL entry.
- New **long** entries in R2-R3 only while the market gate is UP. UNCLEAR and DOWN: no new long
  entries; held positions follow their exits. (SOXS in R2b is governed by its own rules.) [#23]
- Gate checks (pre-registered, dev): `index_timing` = hold SPY (and separately QQQ) only while the
  market gate is UP, else cash; `soxx_timing` = hold SOXX only while the semis gate is UP. Each
  must show MAR ≥ its buy-and-hold MAR in both 2010-14 and 2015-19. A failing gate is reported and
  R2.3 still runs, but **a failed gate check stops R3**. [#10]

R2.2 `strategy/sector_rotation.py`:
- Signal state at t: market gate UP with inputs available **and** `composite_rank` ≤ 3 **and**
  `composite_rank_change20` ≤ 0 **and** `absolute_filter` **and** close > MA50. An ETF is
  **triggered** at t when its signal state is true, it is not held, and at least 5 sessions have
  passed since its last exit fill (state-based, as E1; no "first session" transition, so an ETF
  stopped out while still strong can re-enter). [#4]
- Slot allocator [#8], 3 slots, run each session after exits:

  ```
  free = 3 - held
  candidates = triggered ETFs at t, not held, sorted by composite_rank (then D1 order)
  for etf in candidates:
      if free == 0: break                      # no eviction; extra triggers are skipped
      if etf in {SOXX, XLK} and the other is held: skip   # SOXX and XLK share one slot
      if etf in {SOXX, XLK} and the other is also a candidate:
          take the better composite_rank, skip the other
      take etf (fill t+1 open); free -= 1
  ```
  Skipped triggers are counted; per-signal statistics cover **taken** signals only.
- Exits (2 variants): (a) the R1 rule only; (b) R1 rule, or `composite_rank` > 6, or market gate
  leaves UP, whichever first. Re-entry follows the E1 cooldown (5 sessions).

R2.3 `backtest/rotation_report.py` + `quant backtest rotation`:
- Per signal: return, excess vs SPY, MFE, giveback, holding sessions; bootstrap per discipline.
- Aggregate measurement (not a capital simulation): 3 slots of 1/3, unused slots cash at 0%; daily
  equity curve. Compared with SPY buy-and-hold, monthly-rebalanced equal-weight 12 ETFs,
  `index_timing`, and a **random control** [#26]: same gate, slots, triggers timing and exits; at
  each entry, the ETF is drawn uniformly among ETFs not held that pass `absolute_filter` and
  close > MA50 (SOXX / XLK rule applies); 200 seeds = 20261212 + i.
- Also reported, descriptive only: all four R1 exits under the R2 entry (no re-selection); turnover;
  gate switches per year and days in each state; per-episode table; a run without VOX and VNQ
  (their meaning changed mid-sample).
- The report states the gate lag: MA-based gates miss tops and bottoms (they typically flip after a
  10-20% move); their value is avoiding the long middle of a decline.

Pass (dev, conjunctive; exit variant by higher MAR, tie → (a); gate variant per R2.1):
1. aggregate max DD ≤ 0.70 × SPY max DD;
2. aggregate MAR ≥ SPY MAR and ≥ equal-weight-12 MAR;
3. aggregate CAGR ≥ SPY CAGR − 2.0 pp;
4. 1–3 hold in both 2010-14 and 2015-19;
5. episode robustness holds.
Diagnostics (do not decide): MAR above the random control's 75th percentile; MAR above
`index_timing`. If the ranked system passes but beats neither, the pre-registered fallback
**gate + equal-weight** (all 12 ETFs passing `absolute_filter` and close > MA50, equal weight,
monthly rebalance, only while the market gate is UP with inputs available) is evaluated against
the same criteria 1-5. It replaces ranks in R3 / R4 only if it passes; otherwise the ranked system
is kept, labelled "ranks add no measured value".

Fallback details (approved by the user 2026-12-25):
- Rebalance date = the last session of each month; judged on its close, filled at the next open.
- ETF exit, sell at the next open: at a rebalance the ETF no longer meets the conditions; or on
  **any session's close** the market gate has left UP (checked daily, not only at month end). Once out, it is bought again only at the next rebalance date, even if the
  gate returns to UP earlier.
- R3 "parent ETF active" = the fallback portfolio still holds that ETF at the close of t.
- R3 stock exits follow the variant R2 selects; variant (b) drops the rank condition and is
  otherwise unchanged. A parent ETF leaving the portfolio only stops new stock buys.
- R4 shows the above; ranks are displayed only and produce no action.

**Checkpoint R2:** if it fails, stop before R2b and R3.

## Phase R2b — SOXL / SOXS short-term layer (descriptive, alerts only)

`strategy/leveraged_semis.py`. All levels are computed on **SOXX** bars; the product is only
priced for returns.
- SOXL entry: market gate UP and semis gate UP, and SOXX close > MA50 > MA200, and the last
  confirmed swing high > the previous one (`pivot_columns`).
- SOXS entry: market gate DOWN and semis gate DOWN, and SOXX close < MA50 < MA200, and the last
  confirmed swing high < the previous one.
- Trigger (both): all conditions true at t with both gates' inputs available, flat in that
  product, and ≥ 5 sessions since its last exit fill (state-based, as E1).
- Stop set at entry: 2 × SOXX atr20 against the position (≈ 6× that move in the product, shown);
  trail = chandelier k=3 on SOXX in the trade direction; hard max hold **20 sessions**; also exit
  when the triggering gate leaves its state. Close-judged, next-open filled. No parameter grid.
- Returns twice [#25]: synthetic = fill at the t+1 open; day 1 = ±3 × SOXX (close / open − 1);
  later days ±3 × SOXX close-to-close, compounded daily; exit day ±3 × SOXX (open / prior close
  − 1). Slippage = 3 × the ETF `buy_fill` / `sell_fill`; financing and expense ratio not modelled
  (stated). Real SOXL / SOXS bars where available; both shown with the gap between them.
- No pass criterion: dev has ~4 down episodes. Output is per-trade and per-episode tables; fewer
  than 10 trades per side is labelled "insufficient". The layer can become a dashboard alert after
  Checkpoint R2b; it never becomes a default action before forward observation. No position size
  is shown.
- Rebound catching in a DOWN state is not built (panic re-entry: 61% stop-outs in 2022). Long
  entries resume only when the gate returns to UP.

**Checkpoint R2b:** tables reviewed with the user; user decides whether alerts are shown.

## Phase R3 — Stock layer inside leading sectors (only if R2 passes and the gate check holds)

Universe: baskets A and B (survivorship-biased, labelled optimistic). Stocks map to their ETF via
`resolve_signal_route`.

R3.1 (rules in `strategy/sector_rotation.py`): within ETFs that currently carry an R2 signal, rank
members and keep the top half (at least 1). Ranking variants: relative 126-session return vs own
ETF (**default**) and `near_52w_high` = close / `high_close_252`.
Setups (no grid):
- `breakout`: close > `high_close_50_prior`, volume ≥ 1.5 × `vol_ma20`, close > MA50 > MA200.
- `pullback_reclaim`: close > MA50 and `ma50_slope20` > 0; low ≤ MA20 on at least one of the last
  5 sessions with volume ≤ `vol_ma20` on each such session; then close > prior session high with
  volume ≥ `vol_ma20`.
Exit: the R2-chosen exit variant on the stock's own bars.

R3.2 Report as R2. Key test: **stock signal vs buying its sector ETF at the same fill**, same
window. **Pre-named default** [#6]: ranking = relative return, both setups pooled, basket B, all
sectors pooled. Pass (dev): mean per-signal excess vs own ETF > 0 with the 95% bootstrap interval
above 0, **and** above the 75th percentile of a random-stock control [#11]: for each taken
signal, a random member of the same ETF (baskets A + B, not the signalled stock, with a bar at the
fill) bought at the same fill with the same exit; 200 draws (seed 20261212 + i). The report
carries a beta caveat (stock betas to the ETF are not neutralized). Sectors with fewer than 2
eligible names are excluded from the pool and listed. The `near_52w_high` ranking, single setups,
basket A and per-sector results are display only. Otherwise recommend ETFs only.

**Checkpoint R3**, then the single holdout run of the frozen system (gate variant, exit, R2,
[R3], R2b tables) and its report.

## Phase R4 — Daily use and forward observation

- Rotation scan writes every entry, exit, gate change and alert to `signal_log` (R0.5) with its
  `strategy`, gate states and snapshot / cutoff.
- Web overview page order, blocking rules and contents: see "Daily conclusion page" below.
  Sector-rank rows show active ETF signals; stock setups from `rotation_leaders.yaml` (if R3
  passed); SOXL / SOXS alerts (if allowed at R2b).
- Stock detail page: candles with MA50 / MA200, the user's cost line, trail stop line, signal
  markers (entry, `PROTECT_PROFIT`, `EXIT_TRAIL`), event markers (earnings, FOMC); side panel with
  gain, MFE, distance to trail, and (from B5) earnings implied move and IV rank.
- Watchlist rows: price, change, sparkline, distance to trail, gate state of the stock's sector.
- Telegram, four kinds only: one daily close message (the script conclusion sentence only, per
  "Daily conclusion page"); gate state changes, only when they change; Monday pre-market event preview (B2); inbox
  acknowledgements (B4). No per-signal messages.
- Dashboard `apps/decision_dashboard.py`: tabs "Rotation", "Positions trail", plus Track B tabs.
- buy_the_dip stays the default entry route until ≥ 6 months of forward signals are reviewed with
  the user; panic re-entry stays reference-only.
  (Revised 2026-12-27 by the user, see [step 10](2026-12-26-entry-and-exit-assistant.md): trend_pullback entries
  are shown first, buy_the_dip keeps running below them.)
- Integration smoke test of the full rotation scan path (fixture → Parquet → DuckDB → features →
  gates → rotation → `signal_log` → JSON).

## Track B — Information layer (display and forward log only)

Scope exemption: B adds new free data sources; each follows AGENTS.md (append-only raw,
`source_version`, fetch / availability times, run ID, stale flags, budgets, backoff, fixed-fixture
tests). All source URLs, schedules and free limits are re-verified before each adapter is written.
Every event row carries an IANA timezone with its local time. [#30] Web and third-party text is
untrusted input: stored as data, never executed or followed as instructions. [#20]

B1 Macro and event data (adapters, storage, `events calendar` and `.ics` merged; the descriptive
study and the "Macro & Events" tab are not built).
- FRED / ALFRED adapter (`QUANT_FRED_API_KEY`, set by the user). Series: GDP, CPI, core PCE,
  payrolls, unemployment, 10-year real yield (DFII10). `macro_observations` [#19] has a dedupe key
  (`series_id`, `observation_date`, `released_at_utc`); writer; DuckDB view; reader "latest
  vintage released at or before cutoff". ALFRED gives dates without times, so `available_at_utc`
  is inferred (release date, 08:30 America/New_York for BLS / BEA series) and flagged `inferred`.
  Tests: several vintages per observation date; cutoff picks the right vintage.
- Release calendar from FRED release dates (future scheduled dates included).
- `configs/events/fomc.yaml`: FOMC meeting dates, updated by hand once a year.
- Manual semiconductor events through a CLI like `data add-earnings-date`: Korea exports (1st,
  11th, 21st), TSMC monthly revenue (~10th), SIA monthly sales.
- Federal Register API adapter filtered to BIS export controls and semiconductor tariffs.
- Upcoming earnings dates [#18]: Alpha Vantage `EARNINGS_CALENDAR` into a separate display-only
  table `earnings_calendar_upcoming` (keeps `fetched_at`, since scheduled dates move). It never
  enters `earnings_schedule`, which feeds the blackout rule (`storage/events.py:194`); a test
  asserts the blackout rule does not read it. Shares the Alpha Vantage 25 calls / day budget with
  news; earnings fetch is capped at 1 call / day. Past dates stay on SEC (`ingestion/sec.py`).
- Option expirations computed from the exchange calendar.
- `quant events calendar` writes `data/reports/events/<session>/calendar.json` with 3-day, 1-week
  and 1-month windows, and an `.ics` file the user can subscribe to; every row has source, fetch
  time and timezone.
- Descriptive study (dev only): do R2 / R3 signals filled within 1 session before a major release
  do worse? A filter is adopted only through an amendment. Consensus / surprise data are not
  ingested.

B2 Claude event brief (Claude subscription, via a project skill) [#20].
- New skill `/event-brief`, built like `/daily-brief`: script tables from `calendar.json` are
  spliced verbatim; Claude writes separate sections (context, per-event scenarios such as hot /
  cool CPI → likely effect on the market and semis gates, with source links) and 3 verifiable
  predictions appended to `data/reports/briefs/predictions.jsonl`. **Verifiable** = names a
  symbol or series, a direction or numeric threshold, and a resolution session, and can be
  resolved from repo data alone.
- Validator script (like `assemble.py`), a hard check: spliced tables byte-identical to the
  script output; every number or date in Claude sections appears in `calendar.json` or is tagged
  `unverified`; events not in the calendar go to an "unverified" section with a link.
- Market expectations quoted by Claude are display only: not point-in-time, never stored as data,
  never used by rules or backtests.
- Cadence: weekly full brief (1 month + 1 week) before the first session of the week, anchored on
  the exchange calendar; `/daily-brief` gains a "next 3 sessions" section. Run by hand first;
  automation via `claude -p` only after the subscription usage limits are checked.
- After 3-6 months the prediction hit rate decides whether the brief stays. It never changes a
  gate, a signal, or an alert level.

B3 Sentiment board (code merged).
- Price-derived (from R0.3): `vix_term`, `credit_ratio`, breadth, XLY / XLP, SPHB / SPLV (add the
  two ETFs SPHB, SPLV in B3), SOXX / SPY. Each shows its current value and its 5-year percentile;
  extremes are highlighted.
- Surveys (display only, weekly, stored with publication time as `available_at_utc`): NAAIM
  exposure, CFTC COT (data as of Tuesday, published Friday), AAII per D4. Backfilled survey rows
  carry `availability=inferred`. The CNN index stays on manual import.
- Not built: social media, search trends, leveraged ETF flows.

B4 Inbox (the user's main pain: information scattered across apps and X).
- The user forwards a post or link to the Telegram bot; a `getUpdates` poller (extend the existing
  client, which calls `getUpdates` only for chat discovery) stores text, link, tags and received
  time in an append-only inbox, with a call budget and backoff. Only the configured private chat
  is accepted.
- The nightly brief checks each item against system data and sources and marks it verified /
  conflicts with data / unverified. No scraping of X or apps. Inbox items never feed rules.

B5 Options (display and forward snapshots only; `options snapshot` / `options board` merged, history
starts with the first snapshot run; CBOE put / call not built).
- Market: `^VVIX`, `^SKEW` via the existing Yahoo price path; CBOE daily put / call statistics if a
  stable free page exists (verify).
- Per stock (holdings + semis leaders): earnings implied move from the at-the-money straddle of the
  first expiry after the earnings date, ATM IV, IV rank (once ≥ 1 year of own snapshots exists).
  Source: yfinance `option_chain` (unofficial, current snapshot only). Stored daily, append-only,
  with fetch time, `source_version`, budget and backoff; a missing snapshot is shown as missing.
- No free historical options data, so options cannot be backtested or used in rules. Own
  snapshots build a history for later study through a plan amendment.
- The implied move feeds the dashboard, the stock detail page and the Claude event brief (as
  script data spliced verbatim).
- Not built: max pain, gamma exposure, paid feeds (Polygon, ORATS). Exception (2026-12-30,
  `2026-12-30-gex-dix-sentiment.md`): index-level GEX is shown, display only; no rule reads it.

Dashboard tabs from Track B: "Macro & Events" (calendar, Claude analysis, reaction on the last
release close: SPY return, breadth change, gate states), "Sentiment", "Inbox". Existing briefs
become viewable there too. Display ideas from broker apps such as Futu are layout ideas only.

## Later (separate plan section before any code)

- Earnings gap continuation (needs SEC earnings dates): gap up ≥ 1 ATR on the first session after
  an earnings filing, volume ≥ 2 × `vol_ma20`, close in the upper half of the range, inside a
  leading sector.
- Volatility-targeted size hints (display only).
- Futu OpenAPI (local OpenD) for read-only position sync, quotes and option chains; verify US
  option quote permissions first. Never places orders. Today the repo only uses Futu CSV exports.

## Not in scope

Capital allocation and position sizing, intraday data, models, changes to buy_the_dip or panic
re-entry rules, rebound-catching rules in a DOWN state, new data providers outside Track B.

## Implementation order (development machine, code + unit tests only)

1. R0: done, including Checkpoint R0 (2026-12-25).
2. R1 code (`trend_entry.py`, `exits.py`, `exit_study.py`, CLI, tests): merged. Open: the research
   run on the data device and Checkpoint R1.
3. R2, R2b, R3 code only after the previous checkpoint is reported. R1.4 only after Checkpoint R1.
4. Track B items may be built in parallel; each is independent of Track A results. B1, B3 and B5
   code is merged; B2 and B4 are not built.

## User actions needed

- ~~Approve v3.1 with D1-D4, the fallback details under R2.3, and the trailing exit for `unknown` /
  `manual` / `mixed` positions.~~ Approved 2026-12-25.
- ~~On the data device: backfill (R0.2), build the snapshot, report the data gate table.~~ Done 2026-12-25.
- `.env`: `QUANT_FRED_API_KEY` (B1), `QUANT_SEC_USER_AGENT` (earnings dates).
- ~~Fill `rotation_leaders.yaml` (8 semis, 3 per other sector).~~ Done 2026-12-23
  (`configs/universe/rotation_leaders.yaml`, review_date 2026-12-22).

Mockup: https://claude.ai/artifact/D1eUaCEcBQAZtrL6Ajt3Z1 (web overview + Telegram).

## Daily conclusion page (2026-12-20, user decision; v2 after Sonnet cross-review)

Mockup: https://claude.ai/artifact/ExqqvqcwhBurrXiqGT1z1x (artboard "今日结论"; fictional numbers).
**This is the R4 web overview page order.** Moved out of this page, not dropped:
risk-appetite thermometer and sector ranks → "Rotation" tab; inbox → its own tab. The existing
"Today" tab (posture / regime / candidates) is renamed "Candidates overview" so only one page
answers "what to do today". New tabs are Chinese UI; existing tabs keep English (tests assert
per tab).

### Inputs, pipeline, blocking
- Pipeline order, one run: `update-prices` (full symbol set) → R4 scan → `daily_conclusion.json`
  + script-rendered `daily_conclusion.md` → `portfolio risk` → `/daily-brief`.
  `.claude/skills/daily-brief/symbols.py` reads the R0.2 symbol table, so the set covers every
  gate input and every open position.
- `critical_inputs` = all gate inputs (SPY, SOXX, the 12 sector ETFs for breadth, and HYG, IEF,
  ^VIX, ^VIX3M when gate variant G2 is chosen) + every open position. Today's
  `require_critical_prices` checks only SPY / QQQ / benchmark (quality/prices.py:13, 60-70); R4
  adds a gate-input check on the same visibility rule (`clock.available_at_utc`).
- Any gate input missing or stale → page BLOCKED: blocked reasons, plus last known positions and
  cost from the journal labelled "facts, not advice", plus the fixed line "数据缺失，无结论；请按
  既有止损自查". No conclusion, actions or commentary.
- One position's price missing → that row shows "无法评估（价格缺失）", never a silent HOLD; the
  rest of the page renders.
- `daily_conclusion` BLOCKED and `portfolio_risk` not: page BLOCKED as above; the brief runs in
  portfolio-only mode with no conclusion section. `portfolio_risk` BLOCKED: no brief (as today).

### `daily_conclusion.json` (pydantic, `extra="forbid"`)
- Fields: `as_of_session`, `run_id`, `data_cutoff_utc` (= `clock.available_at_utc(as_of_session)`),
  `generated_at_utc`, `gate_variant`, input stale status per symbol, gate states with days in
  state, `actions[]`, `alerts[]`.
- Each action: `action`, `symbol`, `strategy` (per R1.4 only `buy_the_dip` keeps the old exits; `unknown`, `manual` and `mixed`
  render as trailing-exit positions, e.g. "来源未知（移动止损）"; approved by the user 2026-12-25),
  `reason_code` + params (enum, e.g. `TRAIL_BREAK`, `ROTATION_ENTRY`; page renders text from the
  code), `signal_session`, `earliest_order_session`, `earliest_order_time_utc` (existing names,
  premarket.py:211-235, from `NyseSessionClock.session_open_utc`), `execution_gate`
  (`NOT_EVALUATED` / `PENDING` / `PASSED`; T+30 / T+60 stay forward-only per AGENTS.md).
  **No size or slot field** (sizing is out of scope; slots are an R2 measurement device only).
- SOXL / SOXS (R2b) and other unvalidated layers go to `alerts[]`, shown in a separate
  "提醒（未经前向观察）" box, never in the action list. R2b's "size display hint" is dropped
  for consistency.
- One file per run under `<session>/<run_id>/`, never overwritten; the page shows `run_id` and
  generation time. Every action and alert is also written to the R0.5 `signal_log`, so
  forward review sees what the page showed.
- After `earliest_order_session` opens (clock check), the page marks the actions "已过期".

### Two entry routes (user decision 2026-12-20: two separate blocks)
buy_the_dip stays the default entry route until forward review (R4 bullet above) and keeps its
own regime / posture (premarket.py:317-335). The page shows two labelled blocks,
"轮动（受大盘闸门约束）" and "buy_the_dip（沿用现有 regime，与闸门独立）", each with its own state,
and a fixed conflict line when they disagree (e.g. regime GREEN, gate DOWN). The conclusion
sentence is generated per route by a fixed rule table, never merged into one verdict. Tested per
conflict combination.

### Claude commentary
- `/daily-brief` section 1 ("结论") becomes the spliced script `daily_conclusion.md`; Claude no
  longer writes a conclusion. Claude writes only commentary sections.
- Validator (moved into `src/` as a CLI, called by the skill and re-run by the dashboard on load):
  `daily_conclusion.md` must appear exactly once with a matching sha256. Numbers / dates / tickers
  in commentary that are not in script output are allowed only in an "未验证" section with a source
  link (B2 validator rule); no free-text buy / sell keyword scan. Tickers in commentary are written as
  `[[SYM]]` markers so they can be checked.
- Predictions: symbol ∈ script output ∪ {SPY, QQQ, SOXX}; horizon in sessions; claim has a
  decidable threshold.
- The validator writes a sidecar (conclusion `run_id`, sha256, `validated: true`). The dashboard
  renders commentary only when the sidecar matches the shown conclusion's `run_id`; otherwise it
  shows only a file path. No "stale commentary" display.
- Placement: commentary collapsed by default, below the side panel, under the fixed script line
  "规则结论不因评论改变".
- Web text is untrusted input. Commentary never gates anything; after 3-6 months the user reviews
  the logged predictions and decides keep or remove.

### Side panel, Telegram
- Events: next 3 NYSE sessions computed from the clock; times in the event's IANA zone and
  America/New_York. The event-window wording elsewhere in this plan ("3 days", "next 5 sessions")
  is unified to "next N NYSE sessions".
- Positions summary reuses the R1.4 position structure (gain, MFE, trail, distance); no
  recomputation in the dashboard.
- Telegram daily close message = the script conclusion sentence only; BLOCKED → blocked reasons;
  never Claude commentary.

### Phasing
- After R0 (Track B display work): interim tab with the data status only. No commentary until a
  script conclusion exists.
- R1.4 done: trail actions and buy_the_dip block.
- Rotation actions only at R4. If R2 fails, the rotation block shows "R2 未通过，无轮动信号".

### Tests
Blocked page per stale gate input; single missing position row; BLOCKED combinations of the two
scripts; schema forbids size / slot; reason codes render deterministically; future-shuffle (bars
after t shuffled, conclusion unchanged); records with `available_at_utc > cutoff` ignored; Friday
signal → Monday order, DST week, early-close and holiday fixtures; actions marked expired after
the order session opens; rerun creates a new `run_id` and keeps the old file; dashboard renders
the JSON without recomputing (mismatch fails); SOXL / SOXS never in actions; route-conflict
table; validator rejects an altered conclusion and an unmarked ticker, accepts negated phrases;
sidecar mismatch hides commentary; existing `tests/unit/test_daily_brief_assemble.py` and
dashboard tests still pass.
