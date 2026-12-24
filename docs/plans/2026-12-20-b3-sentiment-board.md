# Track B3 — Sentiment board (sub-plan of 2026-12-12-conservative-rotation.md)

Status: v2 (2026-12-20), cross-review rounds 1-2 absorbed (8/8 accepted, see Review log). Display only: no rule, gate, backtest or
Track A module reads the board or the survey series (D-B13 name scan extended). Price-derived
indicators may enter rules later only through a plan amendment after testing (user decision
2026-12-12). B2, B4, B5 out of scope.

目标：看板显示价格衍生情绪指标（当前值 + 5 年分位、极值高亮）和周度调查指标（CFTC COT 自动、NAAIM/AAII 手动导入），
全部按 cutoff 时点可查。
完成标准：`.venv/bin/python -m pytest -q` 除已知 libomp 环境失败外全部通过；`ruff check .` 无告警；
冒烟 `tests/integration/test_sentiment_board_smoke.py`（fixture 价格 + COT fixture + 手动 CSV → raw → views →
`quant sentiment board` → board.json）通过；看板 Sentiment tab 的渲染函数有单测；测试不发外部请求。

## Facts (checked 2026-12-20)

- `features/risk_appetite.py:19` `build_risk_appetite_features` gives `vix_term` (^VIX / ^VIX3M) and
  `credit_ratio` (HYG / IEF); `features/relative_strength.py:19` gives `breadth`. Inputs need
  `symbol / session_date_ny / close`.
- `configs/sources/prices.yaml` has SPY, XLY, XLP, SOXX, ^VIX3M, HYG, IEF; no SPHB, SPLV.
- No percentile helper exists. CNN fear & greed: manual import (`cli.py:2624`,
  `ingestion/market_context.py:98`) into market observations, series `CNN_FEAR_GREED`.
- Dashboard: `apps/decision_dashboard.py:55-72`, `st.tabs([...])` with `_render_*` per tab.
- CFTC COT via Socrata (no key needed for low volume; tested with curl): TFF Futures Only
  `gpe5-46if`, Legacy Futures Only `6dca-aqww`; filter `cftc_contract_market_code`, date
  `report_date_as_yyyy_mm_dd`. E-mini S&P 500 `13874A`, VIX futures `1170E1`.
- COT release timing: normally Tuesday data on Friday 15:30 ET; the current CFTC schedule
  (cftc.gov ReleaseSchedule) has catch-up releases Wednesday and Friday, each 2 days after the
  report date, 15:30 ET. Holidays can push a release later.
- NAAIM: since 2026-08-01 non-members need a subscription; public data is delayed 3 months; no
  direct file. → manual import only.
- AAII: D4 keeps manual import only (a public `sentiment.xls` link exists, content and terms
  unverified; not fetched automatically).

## Design decisions

- D-S1 Price-derived indicators, computed only by the shared `features/` functions plus simple
  close ratios: `vix_term`, `credit_ratio`, `breadth` (existing), `xly_xlp` = XLY/XLP close,
  `sphb_splv` = SPHB/SPLV close, `soxx_spy` = SOXX/SPY close. Add SPHB and SPLV to
  the `proxies` in `configs/reports/daily_digest.yaml` (backfill on the data device; `bootstrap_start`
  unchanged).
- D-S2 Percentile helper `features/percentile.py::trailing_percentile(series, window=1260,
  min_obs=756)`: the window is the last `window` positions (sessions) including today, taken
  **before** dropping NaN, so gaps never extend the look-back; percent rank of the latest value
  (ties: average rank), `None` with flag `insufficient_history` below `min_obs`. Extremes:
  ≤ 10th or ≥ 90th percentile. Tests with hand-built series, including ties and NaN.
- D-S3 The board reads prices with the existing cutoff-respecting reader
  (`storage/duckdb.py:query_price_history` or `storage/snapshots.py:read_price_snapshot`; the
  implementer picks the one the live scan uses and names it). A missing or stale latest bar
  (latest session ≠ the report session) shows the indicator as `missing` / `stale`, never a
  carried-forward value.
- D-S4 CFTC COT adapter `ingestion/cftc_cot.py`: Socrata `GET
  https://publicreporting.cftc.gov/resource/gpe5-46if.json` with `$where` on contract code and
  report date ≥ (last stored − 21 days; first run 10 years), `$order=report_date_as_yyyy_mm_dd`,
  `$limit`/`$offset` paging; `calls_per_minute: 10`, `daily_call_budget: 20` via `build_guard`.
  Series: leveraged funds net (long − short) and as % of open interest, asset manager net, for
  ES `13874A` and VIX `1170E1`. `source="cftc"`, `source_version="cftc-cot-tff-v1"`.
- D-S4a Storage: a new table `survey_observations` (series_id, observation_date, value, units +
  INGESTION_FIELDS), its own model with a series_id pattern (`COT_*`, `NAAIM_*`, `AAII_*`) and
  its own reader; the existing `MarketObservation` model (`CNN_FEAR_GREED|VIX` only) and
  `query_market_observations` are not changed.
- D-S4b Availability is **exact, never inferred**: `available_at_utc = fetched_at_utc` (fetch or
  import time) for every COT and survey row. Reason: CFTC delays and the NAAIM 3-month public
  delay make any inferred release time unsafe. The reader filters
  `available_at_utc <= cutoff` (equivalently `fetched_at_utc <= cutoff`); a board for a cutoff
  before the first fetch shows the series as `missing`. Percentiles over own history use every
  row visible at the cutoff (a backfill fetched today supplies 10 years of history for today's
  board). This is stricter than the parent plan's "backfilled rows carry availability=inferred"
  (amendment, recorded here). Tests: a row fetched 2026-12-20 is invisible at cutoff 12-14 and
  visible at 12-21; re-fetch of the same observation is deduped (latest fetch ≤ cutoff).
- D-S5 Manual survey import: `quant data import-survey --kind naaim|aaii --file <csv>`. CSV
  columns: NAAIM `date,exposure`; AAII `date,bullish,neutral,bearish` (fractions or percents,
  normalised to fractions; every component must lie in [0, 1] and rows must sum to 1 ± 0.02;
  NAAIM exposure must lie in [-200, 200]). Every COT and survey row is rejected when its
  observation date is after the import / fetch date (NY), and the reader additionally ignores
  rows with observation_date after the cutoff's NY date. Tests: `2030-01-01,80` rejected;
  `120,-10,-10` rejected. `available_at_utc` = import time (D-S4b),
  flag `manual_transcription`. Append-only; re-import of the same rows is
  deduped in the view (latest fetch). `source="manual"`, `source_version="survey-manual-v1"`.
- D-S6 Board `src/quant_system/board/sentiment.py` + `quant sentiment board [--as-of]`: cutoff
  default = run time; report session = latest XNYS session with close ≤ cutoff (same helper as
  `events calendar`). Writes `data/reports/sentiment/<session>/board.json`: per indicator value,
  as-of date, 5-year percentile, extreme flag, source, stale / missing flags; surveys show the
  latest value known at the cutoff plus its percentile over own history when ≥ 156 weeks; CNN
  fear & greed shown if imported.
- D-S7 Dashboard tab "Sentiment" in `apps/decision_dashboard.py`, rendering board.json through a
  pure function `board_to_rows(board) -> list[dict]` (unit tested); the tab only reads files.
  Today `main()` returns early when `reports/daily` is empty and the date picker lists daily
  reports only. Change: the Sentiment tab has its own session picker over
  `reports/sentiment/*/board.json` and renders even when no daily report exists (the daily tabs
  keep their current behaviour and message). The gating is a pure function (e.g.
  `available_views(data_root)`) with unit tests: only sentiment reports → Sentiment available,
  daily tabs show the existing "No daily reports found"; daily without sentiment → Sentiment shows
  "no board yet".
- D-S8 Isolation: the AST import-ban map in `tests/unit/test_layer_boundaries.py` forbids
  `quant_system.board` and `quant_system.events` (any form: `import`, `from … import`, package
  import) in `strategy`, `features`, `backtest`, `decision`; a test feeds
  `from quant_system.board import sentiment` to the checker and expects a violation. The string
  scan additionally gains the `survey_observations` reader name and the `COT_` / `NAAIM_` /
  `AAII_` prefixes. `features/percentile.py` is a pure helper and is allowed.

## Steps

| # | 步骤 | 类别 | 执行者 | 产出 |
|---|------|------|--------|------|
| 1 | D-S1/D-S2：`daily_digest.yaml` 的 `proxies` 加 SPHB、SPLV；`features/percentile.py` + 测试 | 实作 | implementer（Copilot 沙箱无法运行 .venv） | 代码 + 单测 |
| 2 | D-S4/D-S5：COT adapter（假 transport）+ 手动调查导入 CLI + 存储/读取 + 测试（与 1 并行） | 实作 | implementer | 代码 + 单测 |
| 3 | D-S3/D-S6/D-S7/D-S8：board 汇总 + CLI + JSON + 看板 tab + 隔离扫描 + 冒烟 | 实作 | implementer | 代码 + 单测 + 冒烟 |
| 4 | preflight：全量 pytest、ruff、diff 范围、无网络 | 操作 | operator | 检查结果 |
| 5 | 检查点 B3：向用户报告 | 汇报 | 主 session | 报告 |

## Review log

Round 1 (gpt-6.1-sol, 5 findings, all accepted): `MarketObservation` model restricts series →
new `survey_observations` table (D-S4a); existing reader filters on fetched_at and inferred times
are unsafe → exact availability = fetch time (D-S4b, D-S5); dashboard early return → independent
Sentiment picker (D-S7); string scan bypassable → AST ban on `quant_system.board` / `events`
(D-S8).
Round 2 (gpt-6.1-sol, 3 findings, all accepted): percentile window by positions before NaN drop
(D-S2); future observation dates rejected (D-S5); AAII components in [0, 1] (D-S5).

需要我手动：
- [ ] 去哪里：数据机
      做什么：`quant data update-prices --symbols 'SPHB,SPLV' --backfill-start 2009-01-01`，然后 `quant data cftc-cot`、`quant sentiment board`
      带回来：board.json 中 missing / insufficient_history 的指标
      阻塞哪一步：不阻塞
- [ ] 去哪里：NAAIM 会员页 / AAII 结果页
      做什么：按 D-S5 的 CSV 列整理后 `quant data import-survey`
      带回来：不需要
      阻塞哪一步：不阻塞
