# Conservative right-side system: trend first, exits first, then sectors and stocks

Status: draft v3 (2026-12-12). v2 was cross-reviewed (Sonnet, 20 findings absorbed); v3 folds in
the code-vs-plan check and the 2026-12-12 user decisions below. **v3 needs one cross-review
(non-Opus model, effort high) before any code.** Predecessor: `2026-12-03-right-side-structure.md`
(trend_pullback FAIL, levels FAIL, panic re-entry reference-only).

## Why

1. Single-symbol entry rules (dip, pullback, panic) with fixed holds produced no robust edge. The
   user's own experience agrees: Apr–Jun 2026 almost any entry won, after Oct 2026 almost any entry
   lost. **The market / sector trend state dominates entry rules**, so the system is built around
   trend judgment. Trend following's documented benefit is lower drawdown, not large excess return.
2. The user's real loss (MU 2026: bought March, did not sell at the June and October highs, cut in
   November) was an **exit** failure. `decision/positions.py` applies buy_the_dip fixed stop /
   target / 20-session time exits to every position; there is no profit protection.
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

## Two tracks

- **Track A — strategy research** (R0 → R1 → R2 → R3 → holdout → R4). Sequential, stops at every
  checkpoint.
- **Track B — information layer** (B1 macro and events data, B2 Claude event brief, B3 sentiment
  board). Display and forward logging only; **never feeds a rule, gate, or backtest**. May start
  after R0 and run between Track A checkpoints.

## Evaluation discipline (Track A, every phase)

- **Dev / holdout with embargo.** Hard maximum hold 252 sessions. Dev entries 2010-03-01 ..
  2019-12-31, so every dev trade closes by 2020-12-31. Holdout entries 2021-01-01 .. latest; trades
  open at the data end are marked to market and flagged `open`. 2020 entries are used by neither.
- **Holdout once, at the end**, on the frozen system after Checkpoint R3 (or R2 if R3 is not
  reached). 2021+ was partly seen (panic report, the MU loss), so the holdout is weak evidence;
  forward observation (R4) is the final judge. The R1.3 MU illustration reads the journal, is
  display only, and does not count as holdout use.
- **Dev limits.** 2010-2019 holds ~4 stress episodes; every report lists 2011-07..10,
  2015-08..2016-02, 2018-10..12 separately. Down-trend rules (R2b) cannot be validated on dev.
- **Pre-registered candidates only.** Anything outside the lists below needs a plan amendment.
  Multiplicity is stated per phase.
- **Benchmarks:** buy-and-hold of the comparator over the same window (entry fill to exit fill):
  SPY for ETFs; for stocks also QQQ and the stock's own sector ETF.
- **Uncertainty:** existing `backtest/levels_validation.bootstrap_diff`, unchanged. It already
  takes `n_boot` / `seed`, and the block is the key of the input dict, so callers key by **entry
  calendar quarter**. 95% interval, seed 20261212, 5000 draws. It resamples the **mean**; all pass
  criteria are stated on means, medians are reported alongside.
- **Data limits:** provider-adjusted prices, inferred `available_at_utc` in the research snapshot,
  hindsight-selected baskets. Results are optimistic. Research snapshot: the new R0 snapshot
  (`critical_gap_policy=block_session`), frozen before any R1 run.
- **Timing fields:** each trade row carries `signal_session`, `earliest_order_session`,
  `fill_session`, `exit_signal_session`, `exit_fill_session`, `snapshot_run_id`. Decide on the
  close of t, fill at the open of t+1 with `buy_fill` / `sell_fill` slippage; a gap through a stop
  fills at the open.
- **Code placement:** rules in `strategy/`, features in `features/`, shared by scan and backtest.
  New modules: `strategy/exits.py`, `strategy/trend_gate.py`, `strategy/sector_rotation.py`
  (not `rotation.py`, to avoid `decision/rotation.py`), `strategy/leveraged_semis.py`.
- **Every phase** ships unit tests on hand-built bars, a future-shuffle test (decisions at t
  unchanged when bars after t are permuted), and an integration smoke test in `tests/integration/`
  (snapshot fixture → features → rule → JSON). `ruff check` only; never `ruff format`.

## Phase R0 — Foundations (no research results)

R0.1 Layer boundaries. `tests/unit/test_layer_boundaries.py` has one `BANNED` module; change it to
a per-layer ban map, then add: `strategy` and `features` must not import `decision`. No current
violations. Track B modules: `ingestion` may not import `strategy` / `decision`.

R0.2 Data. Add to the price config and backfill through the existing Yahoo path (no new provider):
`SOXL`, `SOXS`, `^VIX3M`, `HYG`, `IEF`, plus any `rotation_leaders.yaml` member not yet covered.
Build one new research snapshot containing all old symbols plus these; record its run ID here.
Cash earns 0% in every study (SGOV starts 2020, so it is display only).

R0.3 Features (`features/`, shared):
- `technical.py`: `ma200_slope20` (same form as `ma50_slope20`), `high_close_252`
  (252-session highest close), `high_close_50_prior` (highest close of the prior 50 sessions).
- New `features/relative_strength.py`: 63 / 126-session return ranks across the 12 sector ETFs,
  composite rank, 20-session rank change, absolute filter (126-session ETF return > SPY's),
  breadth (share of the 12 ETFs with close > MA50).
- New `features/risk_appetite.py` (price-derived sentiment): `vix_term` = VIX / VIX3M,
  `credit_ratio` = HYG / IEF and its MA50.
- `vol_ma20` stays in `features/structure.py`; R3 calls it from there. Lower highs use
  `confirmed_pivots` from `features/structure.py` (confirmation lag included).

R0.4 Journal strategy tag (schema change). `signal_id` is a bare uuid5 and `OpenPosition` has no
strategy field. Add a nullable `strategy` column to `fills_manual` and `paper_fills` (idempotent
`ALTER TABLE` when missing) and to `OpenPosition`. Legacy rows: `signal_id` present → treated as
`buy_the_dip`; absent → `manual`. Tests: migration on an old database, reconstruction with mixed
rows.

R0.5 Universe files.
- `backtest_core.yaml` baskets unchanged (A optimistic, B decides). Verify B members against
  end-2010 market cap (still marked "verify"); record the result; replace none without an
  amendment.
- New live list `configs/universe/rotation_leaders.yaml`: semiconductors 8 names, every other
  sector 3; each entry carries `review_date`; reviewed quarterly by hand. Readers: the R4 scan and
  a display badge on the watchlist report (`decision/watchlist.py`); never backtests or models
  (enforced in `tests/unit/test_layer_boundaries.py`).

**Checkpoint R0:** snapshot ID, data coverage table (first date per new symbol), B-basket check.

## Phase R1 — Exit rules (highest value, independent of entry edge)

R1.1 `strategy/exits.py`, pure functions, close-based, `atr20`. Candidates (4 + 2 controls;
multiplicity 4):
- `chandelier_3`, `chandelier_4`: exit when close < highest close since entry − k × current atr20.
- `ma50_break`: close < MA50 on 2 consecutive sessions.
- `profit_lock`: initial stop = entry fill − 2 × atr20 (signal session); highest close ≥ entry + 2R
  → stop = max(stop, entry fill); ≥ entry + 4R → stop = max(stop, chandelier k=3).
- Controls `hold_252`, `hold_20`. Every rule also exits at 252 sessions.
Per trade: reason, MFE (highest close since entry / entry fill − 1), realized return, giveback =
(MFE − realized) / MFE when MFE > 0; MFE ≤ 0 trades counted separately.

R1.2 `backtest/exit_study.py` + `quant backtest exit-study`. Per-symbol in/out system with
re-entry: entry E1 = close > MA50 and `ma50_slope20` > 0 on t and not both on t−1; enter at t+1 open
when flat; exit by rule; re-enter on the next E1. Versus buy-and-hold over the dev span. Metrics:
CAGR, max DD, MAR, time in market, round trips, MFE / giveback table, per-episode table.
Populations reported separately: ETFs (12 sector + SPY + QQQ), basket B, basket A (never decides).
Semiconductors (SOXX + semis members) shown as a separate descriptive table.

Pass (dev), on **ETFs and on basket B separately**: median over symbols of (rule max DD /
buy-and-hold max DD) ≤ 0.75 **and** median CAGR shortfall ≤ 2.0 pp / year. Among passers: highest
median MAR; within 0.05 MAR is a tie, simpler wins (`ma50_break` > `chandelier_4` >
`chandelier_3` > `profit_lock`). E2 (historical buy_the_dip / trend_pullback signals) reported only.

R1.3 MU 2026 illustration (see discipline). Printed after the selection is recorded.

**Checkpoint R1:** table + chosen rule. If none pass, stop and report.

R1.4 (after R1 passes) `decision/positions.py`:
- `strategy == buy_the_dip` positions keep today's exits unchanged (low / high touch, 20-session
  time exit). Every other position gets the chosen trail rule; the fixed target and time exit are
  dropped for them.
- Trail rules are close-based, unlike today's low / high touch; this difference is intended and
  shown in the output.
- `_load_daily_bars` loads only the `as_of` bar; trail positions load bars from the first-fill
  session to `as_of`.
- Entry = average entry price; trail base and MFE = highest close since the first-fill session.
  A manual `stop_price` is kept: effective stop = max(manual stop, trail level).
- New actions `PROTECT_PROFIT` (trail above entry) and `EXIT_TRAIL` (trail hit on the close).
  Workbench and Telegram show gain, MFE, trail level, distance to trail per position.
- Tests: give-back path, no-MFE path, multi-fill position, manual stop above trail, buy_the_dip
  position unchanged.

## Phase R2 — Trend gates + sector ETF rotation

R2.1 `strategy/trend_gate.py`, three states with hysteresis (state changes only after the raw
condition for the new state held 5 consecutive sessions; otherwise the previous state stays).
- **Market gate (SPY):** UP raw = close > MA200 and `ma200_slope20` > 0 and breadth ≥ 50%.
  DOWN raw = close < MA200 and `ma200_slope20` < 0 and breadth < 50%. Otherwise UNCLEAR.
- **Semis gate (SOXX):** UP raw = close > MA200 and `ma200_slope20` > 0 and close > MA50.
  DOWN raw = close < MA200 and `ma200_slope20` < 0 and close < MA50. Otherwise UNCLEAR.
- Gate variants (multiplicity 2): **G1** = price only, as above; **G2** = G1 where UP raw also
  requires `credit_ratio` > its MA50, and DOWN raw is also met when price says UNCLEAR but
  `vix_term` > 1 on ≥ 3 of the last 5 sessions and `credit_ratio` < its MA50. G2 is chosen only if
  its R2 aggregate MAR beats G1 by > 0.05; otherwise G1 (simpler).
- New entries anywhere in Track A only while the market gate is UP. UNCLEAR and DOWN: no new long
  entries; held positions follow their exits.
- Gate checks (pre-registered, dev): `index_timing` = hold SPY (and separately QQQ) only while the
  market gate is UP, else cash; `soxx_timing` = hold SOXX only while the semis gate is UP. Each
  must show MAR ≥ its buy-and-hold MAR in both 2010-14 and 2015-19. A failing gate is reported and
  R2.3 still runs, but the report says the gate does not hold up.

R2.2 `strategy/sector_rotation.py`:
- Signal: market gate UP **and** ETF in the top 3 composite ranks **and** rank now ≤ rank 20
  sessions ago **and** passes the absolute filter **and** close > MA50. Entry trigger: first
  session all hold after one when they did not.
- **SOXX and XLK in the top 3 together take one slot** (SOXX ⊂ XLK); the next-ranked ETF fills
  the freed slot.
- Exits (2 variants): (a) the R1 rule only; (b) R1 rule, or rank drops below 6, or market gate
  leaves UP, whichever first.

R2.3 `backtest/rotation_report.py` + `quant backtest rotation`:
- Per signal: return, excess vs SPY, MFE, giveback, holding sessions; bootstrap per discipline.
- Aggregate measurement (not a capital simulation): 3 slots of 1/3, unused slots cash at 0%; daily
  equity curve. Compared with SPY buy-and-hold, monthly-rebalanced equal-weight 12 ETFs,
  `index_timing`, and a **random control** (same gate and slots, ETFs drawn uniformly among those
  passing the absolute filter and close > MA50; 200 seeds).
- Also reported, descriptive only: all four R1 exits under the R2 entry (no re-selection); turnover;
  gate switches per year and days in each state; per-episode table; a run without VOX and VNQ
  (their meaning changed mid-sample).
- The report states the gate lag: MA-based gates miss tops and bottoms (they typically flip after a
  10-20% move); their value is avoiding the long middle of a decline.

Pass (dev, conjunctive; exit variant by higher MAR, tie → (a); gate variant per R2.1):
1. aggregate max DD ≤ 0.70 × SPY max DD;
2. aggregate MAR ≥ SPY MAR and ≥ equal-weight-12 MAR;
3. aggregate CAGR ≥ SPY CAGR − 2.0 pp;
4. 1–3 hold in both 2010-14 and 2015-19.
Diagnostics (do not decide): MAR above the random control's 75th percentile; MAR above
`index_timing`. If it passes but beats neither, the report concludes "the gate does the work" and
R3 / R4 use gate + equal-weight ETFs instead of ranks.

**Checkpoint R2:** if it fails, stop before R2b and R3.

## Phase R2b — SOXL / SOXS short-term layer (descriptive, alerts only)

`strategy/leveraged_semis.py`. All levels are computed on **SOXX** bars; the product is only
priced for returns.
- SOXL entry: market gate UP and semis gate UP, and SOXX close > MA50 > MA200, and the last
  confirmed swing high > the previous one; trigger = first session all hold.
- SOXS entry: market gate DOWN and semis gate DOWN, and SOXX close < MA50 < MA200, and the last
  confirmed swing high < the previous one; trigger = first session all hold.
- Stop set at entry: 2 × SOXX atr20 against the position; trail = chandelier k=3 on SOXX in the
  trade direction; hard max hold **20 sessions**; also exit when the triggering gate leaves its
  state. No parameter grid.
- Returns twice: synthetic (±3 × SOXX daily return, compounded daily, to include volatility decay)
  and real SOXL / SOXS bars where available; both shown with the gap between them.
- No pass criterion: dev has ~4 down episodes. Output is per-trade and per-episode tables. The
  layer can become a dashboard alert after Checkpoint R2b; it never becomes a default action
  before forward observation. Size is a display hint only.
- Rebound catching in a DOWN state is not built (panic re-entry: 61% stop-outs in 2022). Long
  entries resume only when the gate returns to UP.

**Checkpoint R2b:** tables reviewed with the user; user decides whether alerts are shown.

## Phase R3 — Stock layer inside leading sectors (only if R2 passes)

Universe: baskets A and B (survivorship-biased, labelled optimistic). Stocks map to their ETF via
`resolve_signal_route`.

R3.1 (rules in `strategy/sector_rotation.py`): within ETFs that currently carry an R2 signal, rank
members and keep the top half. Ranking variants (multiplicity 2): relative 126-session return vs
own ETF (default) and `near_52w_high` = close / `high_close_252`; tie → relative return.
Setups (both, no grid):
- `breakout`: close > `high_close_50_prior`, volume ≥ 1.5 × `vol_ma20`, close > MA50 > MA200.
- `pullback_reclaim`: close > MA50 and `ma50_slope20` > 0; low ≤ MA20 on at least one of the last
  5 sessions with volume ≤ `vol_ma20` on each such session; then close > prior session high with
  volume ≥ `vol_ma20`.
Exit: the R2-chosen exit variant on the stock's own bars.

R3.2 Report as R2. Key test: **stock signal vs buying its sector ETF at the same fill**, same
window. Pass (dev, **all sectors pooled**, basket B): mean per-signal excess vs own ETF > 0 with
the 95% bootstrap interval above 0. Basket A and per-sector results (2-4 names each) are
display only. Otherwise recommend ETFs only.

**Checkpoint R3**, then the single holdout run of the frozen system (gate variant, exit, R2,
[R3], R2b tables) and its report.

## Phase R4 — Daily use and forward observation

- Workbench "Rotation board": market and semis gate state with reasons and days in state, risk
  appetite (`vix_term`, `credit_ratio`), sector ranks and change, active ETF signals, stock setups
  from `rotation_leaders.yaml` (if R3 passed), SOXL / SOXS alerts (if allowed at R2b), position
  trail alerts (R1.4).
- Telegram: one line for gate states, new signals, trail alerts.
- Dashboard `apps/decision_dashboard.py`: add tabs "Rotation", "Positions trail" (and Track B tabs).
- Forward log: every signal and alert appended to paper / journal records with its `strategy`.
  buy_the_dip stays the default entry route until ≥ 6 months of forward signals are reviewed with
  the user; panic re-entry stays reference-only.
- Integration smoke test of the full rotation scan path.

## Track B — Information layer (display and forward log only)

Scope exemption: B1 adds new free data sources; each follows AGENTS.md (append-only raw,
`source_version`, fetch / availability times, run ID, stale flags, budgets, backoff, fixed-fixture
tests). All source URLs, schedules and free limits are re-verified before each adapter is written.

B1 Macro and event data.
- FRED / ALFRED adapter (`QUANT_FRED_API_KEY`, set by the user). Series: GDP, CPI, core PCE,
  payrolls, unemployment, 10-year real yield (DFII10). Vintages are kept: verify that the
  `macro_observations` dedupe key holds several rows per `observation_date` (one per
  `released_at_utc`); change the key with a schema test if it does not. No code reads or writes
  this table today, so this is a new adapter and reader.
- Release calendar from FRED release dates (future scheduled dates included).
- `configs/events/fomc.yaml`: FOMC meeting dates, updated by hand once a year.
- Manual semiconductor events through a CLI like `data add-earnings-date`: Korea exports (1st,
  11th, 21st), TSMC monthly revenue (~10th), SIA monthly sales.
- Federal Register API adapter filtered to BIS export controls and semiconductor tariffs.
- Upcoming earnings dates: Alpha Vantage `EARNINGS_CALENDAR`, sharing the existing Alpha Vantage
  key and call budget; each fetch keeps `fetched_at` because scheduled dates move. Past dates
  stay on SEC (`ingestion/sec.py`).
- Option expirations computed from the exchange calendar.
- `quant events calendar` writes `data/reports/events/<session>/calendar.json` with 3-day, 1-week
  and 1-month windows; every row has source and fetch time.
- Descriptive study (dev only): do R2 / R3 signals filled within 1 session before a major release
  do worse? A filter is adopted only through an amendment. Consensus / surprise data are not
  ingested.

B2 Claude event brief (Claude subscription, via a project skill).
- New skill `/event-brief`, built like `/daily-brief`: the script output (`calendar.json`) is the
  only source of dates and values. Claude searches the web for context (prior values, market
  expectations, related news), writes per-event scenarios (e.g. hot / cool CPI → likely effect on
  the market and semis gates) with source links, and 3 verifiable predictions appended to
  `data/reports/briefs/predictions.jsonl`.
- Validator script (like `assemble.py`), a hard check: rejects any change to calendar dates or
  values; events Claude found that are not in the calendar go to an "unverified" section with a
  link.
- Market expectations quoted by Claude are display only: not point-in-time, never stored as data,
  never used by rules or backtests.
- Cadence: weekly full brief (1 month + 1 week) before the first session of the week, anchored on
  the exchange calendar; `/daily-brief` gains a "next 3 sessions" section. Run by hand first;
  automation via `claude -p` only after the subscription usage limits are checked.
- After 3-6 months, the prediction hit rate decides whether the brief stays and whether it may
  raise dashboard alert levels. It never changes a gate or a signal.

B3 Sentiment board.
- Price-derived (from R0.3): `vix_term`, `credit_ratio`, breadth, XLY / XLP, SPHB / SPLV (add the
  four ETFs in B3), SOXX / SPY. Each shows its current value and its 5-year percentile; extremes
  are highlighted.
- Surveys (display only, weekly, stored with publication time as `available_at_utc`): AAII
  bull-bear spread, NAAIM exposure, CFTC COT (data as of Tuesday, published Friday). The CNN index
  stays on manual import.
- Not built: social media, search trends, leveraged ETF flows.

Dashboard tabs from Track B: "Macro & Events" (calendar, Claude analysis, reaction on the last
release close: SPY return, breadth change, gate states) and "Sentiment". Existing briefs become
viewable there too.

## Later (separate plan section before any code)

- Earnings gap continuation (needs SEC earnings dates): gap up ≥ 1 ATR on the first session after
  an earnings filing, volume ≥ 2 × `vol_ma20`, close in the upper half of the range, inside a
  leading sector.
- Volatility-targeted size hints (display only).

## Not in scope

Capital allocation and position sizing, intraday data, models, changes to buy_the_dip or panic
re-entry rules, rebound-catching rules in a DOWN state, new data providers outside Track B.

## User actions needed

- Approve v3 after its cross-review.
- `.env`: `QUANT_FRED_API_KEY` (B1), `QUANT_SEC_USER_AGENT` (earnings dates).
- ~~Fill `rotation_leaders.yaml` (8 semis, 3 per other sector) at R0.5.~~ Done 2026-12-23
  (`configs/universe/rotation_leaders.yaml`, review_date 2026-12-22).

## Cross-review of v3 (Sonnet, effort high, 2026-12-12) — fixes pending, fold into v3.1

Blockers:
1. `strategy` tag: `reconstruct_open_positions` resets cost / entry time on reopen but not
   `signal_id`, `stop_price`, `target_price` (decision/journal.py:56-71); reset them and `strategy`
   on reopen. Legacy `signal_id` may come from trend_pullback / panic_reentry, so use `unknown`
   (old exits) unless the route is recorded.
2. buy_the_dip time exit is `holding_sessions: 5` (configs/strategy/buy_the_dip.yaml:14), not 20.
   Fix the text; control becomes `hold_5` or 20 is justified.
3. No home for the forward signal log: SQLite has fills only. Add a `signal_log` (SQLite
   operational state) in R0 with signal session, availability, strategy, gate state, snapshot ID.
4. R1.2 / R2.2 re-entry on a transition can leave chandelier / profit_lock in cash for good. Use
   "state true and flat, after a k-session cooldown", identical for all exits.
5. R1 pass is only vs buy-and-hold, so E1 gets credit for the exit. Also pass vs E1 + `hold_252`;
   define the selection population, tie = within 0.05 of the best, minimum round trips.

Major:
6. State the real number of dev comparisons; R3 passes only on one pre-named default, others
   descriptive (or 99% interval).
7. Gate state machine as a table: initial state, UP→DOWN path, broken runs, blocked sessions; gate
   runs from snapshot start, dev / holdout only masks entries; one test per transition.
8. Slot allocator as pseudocode (SOXX / XLK keep rule, eviction, ties, composite definition);
   per-signal stats only for taken signals.
9. Dev boundary: force-close at a fixed date, attribute straddling trades, truncation test (results
   unchanged when data after 2020-12-31 is deleted).
10. Sub-period MAR rests on ~3 episodes: add "no sign reversal when any one episode is removed";
    failed gate check stops R3.
11. R3 needs a random-stock control in the same ETF, N ≥ 100, beta caveat; small sectors give 0-1
    names.
12. Bootstrap is a ratio of sums keyed by `by_month` (levels_validation.py:235-258): add a
    `by_quarter` / longer-block helper; overlapping trades make intervals too narrow.
13. Scan = backtest: E1 to `strategy/`, apply the 252 cap live too, reconcile with the existing
    `trail_atr` (atr14) in `signal_outcomes.simulate_trade`.
14. Use `pivot_columns` once, not per-day `confirmed_pivots` (structure.py:99-110); pivot usable
    only at t+L test.
15. Data gate before R1: first date, zero-OHLC share (`price_quality_mask`), SOXL / SOXS split
    adjustment, 2009 backfill path (`bootstrap_start: 2021-01-01`), fixture tests; fallback if
    VIX3M is short (drop G2).
16. Adjustment seams (ingestion/prices.py:25-28) can shift `credit_ratio` / slopes live vs dev;
    re-fetch full history for gate symbols or test seam sensitivity.
17. SQLite has no `ADD COLUMN IF NOT EXISTS`: use `PRAGMA table_info`. Add `PROTECT_PROFIT` /
    `EXIT_TRAIL` to `ACTION_REQUIRED` (decision/positions.py:20-26).
18. Alpha Vantage future earnings dates must not enter `earnings_schedule` (feeds the blackout
    rule, storage/events.py:156-194): separate display-only table + test; shares the 25-call/day
    budget with news.
19. `macro_observations` has no dedupe key, writer, view or reader: all new. Key (series_id,
    observation_date, released_at_utc); ALFRED gives dates, so `available_at_utc` is inferred and
    flagged; "latest vintage as of cutoff" test.
20. Event brief: splice script tables verbatim (daily-brief pattern), Claude writes separate
    sections; numbers / dates in them must appear in `calendar.json` or be tagged unverified.
    Drop "hit rate may raise alert levels". Define "verifiable". Treat web text as untrusted.
21. AAII is members-only: manual import or drop; backfilled survey availability flagged `inferred`.
22. Smoke path per phase must list Parquet and DuckDB stages (AGENTS.md), Track B too.

Minor: 23 scope "UP only" to long entries in R2-R3; 24 fallback exit if R1 fails; 25 R2b synthetic
fill details (open-to-close day 1), costs, SOXX-unit stop ≈ 6× in product, minimum trade count;
26 one tie threshold everywhere, define the random control fully; 27 list the 12 ETFs (map uses
VOX / VNQ, prices.yaml has XLC / XLRE), breadth / benchmark overlap; 28 B-basket check needs a
source and rule or is dropped; 29 define R for profit_lock, all stops close-judged, next-open
filled; 30 event rows carry IANA timezone.

## Display design (2026-12-12, user discussion) — fold into v3.1

Mockup: https://claude.ai/artifact/D1eUaCEcBQAZtrL6Ajt3Z1 (web overview + Telegram).
- Web page order: gates (SPY, SOXX) and risk-appetite thermometer → "to do today" actions →
  positions with trail levels → sector ranks → next 5 sessions events → Claude brief (labelled
  commentary) → inbox.
- Telegram, four kinds only: one daily close message; gate state changes only when they change;
  Monday pre-market event preview; inbox acknowledgements. No per-signal spam.
- Inbox (the user's main pain: information scattered across apps and X): the user forwards a
  post or link to the bot; the bot stores it (text, link, tags, received time) in an append-only
  inbox; the nightly brief checks each item against system data and sources, and marks it
  verified / conflicts with data / unverified. No scraping of X or apps. Inbox items never feed
  rules. Needs a Telegram `getUpdates` poller with budgets (current client only sends).
- Calendar export: the events calendar is also written as an `.ics` file the user subscribes to
  in their phone calendar.

## Display and options additions (2026-12-12, user decision) — fold into v3.1

Display ideas taken from broker apps such as Futu (layout ideas only, no copied design):
- Stock detail page: candles with MA50 / MA200, the user's cost line, the trail stop line,
  signal markers (entry, PROTECT_PROFIT, EXIT_TRAIL) and event markers (earnings, FOMC); side panel
  with gain, MFE, distance to trail, earnings implied move, IV rank. Mockup artboard "个股详情".
- Sector heatmap (12 ETFs, colour = change, size = weight) next to the rank table.
- Watchlist rows: price, change, sparkline, distance to trail, gate state of the stock's sector.
- Futu OpenAPI (local OpenD; free for account holders): later option for read-only position sync
  (replaces manual `journal add-fill`), quotes and option chains. Verify US option quote
  permissions first. Read-only; never places orders. Today the repo only uses Futu CSV exports.

B5 Options (display and forward snapshots only; the repo has no options data today):
- Market: `^VVIX`, `^SKEW` via the existing Yahoo price path (with `^VIX`, `^VIX3M` from R0.2);
  CBOE daily put / call statistics if a stable free page exists (verify).
- Per stock (holdings + semis leaders): earnings implied move from the at-the-money straddle of the
  first expiry after the earnings date, ATM IV, IV rank (once ≥ 1 year of own snapshots exists).
  Source: yfinance `option_chain` (unofficial, current snapshot only). Stored daily, append-only,
  with fetch time, source_version, budget and backoff; a missing snapshot is shown as missing.
- No free historical options data, so options cannot be backtested or used in rules. Own
  snapshots build a history for later study through a plan amendment.
- The implied move feeds the dashboard, the stock detail page and the Claude event brief
  (as script data spliced verbatim).
- Not built: max pain, gamma exposure, paid feeds (Polygon, ORATS).

## Daily conclusion page (2026-12-20, user decision; v2 after Sonnet cross-review) — fold into v3.1

Mockup: https://claude.ai/artifact/ExqqvqcwhBurrXiqGT1z1x (artboard "今日结论"; fictional numbers).
**Supersedes the web page order in "Display design" above.** Moved out of this page, not dropped:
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
- Each action: `action`, `symbol`, `strategy` (`unknown` renders as "旧规则（buy_the_dip 出场）"),
  `reason_code` + params (enum, e.g. `TRAIL_BREAK`, `ROTATION_ENTRY`; page renders text from the
  code), `signal_session`, `earliest_order_session`, `earliest_order_time_utc` (existing names,
  premarket.py:211-235, from `NyseSessionClock.session_open_utc`), `execution_gate`
  (`NOT_EVALUATED` / `PENDING` / `PASSED`; T+30 / T+60 stay forward-only per AGENTS.md).
  **No size or slot field** (sizing is out of scope; slots are an R2 measurement device only).
- SOXL / SOXS (R2b) and other unvalidated layers go to `alerts[]`, shown in a separate
  "提醒（未经前向观察）" box, never in the action list. R2b's "size display hint" is dropped
  for consistency.
- One file per run under `<session>/<run_id>/`, never overwritten; the page shows `run_id` and
  generation time. Every action and alert is also written to the review-item-3 `signal_log`, so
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
  link (review item 20); no free-text buy / sell keyword scan. Tickers in commentary are written as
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
