# Track B6 — Scheduled information refresh, calendar tab, industry board

Sub-plan of `docs/plans/2026-12-12-conservative-rotation.md` (Track B). Status: v3 (2026-12-29), cross-review rounds 1-2 absorbed (see Review log).
Display and forward log only: no rule, gate, backtest or Track A module reads any of it. Copied to
`docs/plans/2026-12-29-b6-info-refresh-industry.md` once it passes review. B2, B4, R1.4+ out of scope.

目标：收盘后自动刷新宏观、日历、情绪、期权和半导体行业数据，并在看板中新增 Calendar 与 Industry 两页。
完成标准：`.venv/bin/python -m pytest -q` 除已知 libomp 环境失败外全部通过；`.venv/bin/ruff check .` 无告警；
冒烟 `tests/integration/test_info_refresh_smoke.py`（假 transport → raw Parquet → DuckDB view → 四个 board JSON →
看板行）与 `tests/integration/test_industry_smoke.py` 通过；测试不发外部请求。

## Facts (checked 2026-12-29)

- `operations/` calls none of the B1/B3/B5 commands; their fetch logic lives inside Typer functions
  in `src/quant_system/cli.py` (fred 1007-1112, federal-register 1115, cftc-cot 1169,
  earnings-calendar 1265, options 1482, boards 1413 / 1541 / 1575).
- `tick_session_jobs` (`operations/session_jobs.py`): result `COMPLETED/DEGRADED/SUCCESS/SKIPPED/
  UNAVAILABLE` → job DONE; anything else → FAILED and retried up to `pipeline_attempts` (2), after
  `pipeline_backoff_minutes`. A FAILED active job makes every later tick in its window exit 2. All
  kinds except `snapshot_*` are sent to Telegram. `recover()` also notifies interrupted jobs.
- `DailySchedule.session_jobs` is a Literal tuple; `extra="forbid"`.
- The daily pipeline updates digest-universe symbols, digest proxies and `^VIX`. It does not update
  VOX, VNQ, ^VIX3M, HYG, IEF, SPHB, SPLV, ^VVIX, ^SKEW, which the sentiment board needs
  (`board/sentiment.py` EXTRA_SYMBOLS + rotation breadth members).
- Options reader uses the latest run marker per (symbol, quote_session); an empty / failed later run
  hides an earlier good one (D-O3b). A failed symbol must be retried alone.
- `fred-backfill` appends every vintage of every series on each call (append-only).
- `available_views()` / tab list in `apps/decision_dashboard.py`: no calendar view.
- Live GET probes, 2026-12-29, no key:
  - TWSE `https://openapi.twse.com.tw/v1/opendata/t187ap05_L` → 200, JSON list, one row per company
    for the latest month only. Keys: 出表日期 (ROC `1151217`), 資料年月 (ROC `11511`), 公司代號,
    營業收入-當月營收, -上月營收, -去年當月營收 (thousand TWD).
  - Census `https://www.census.gov/construction/c30/xlsx/privsatime.xlsx` → 200, 198 kB, has a
    "Data center" column (seasonally adjusted annual rate). `release.xlsx` has none.
  - WSTS page `https://www.wsts.org/67/Historical-Billings-Report` → 200, links
    `.../media/f/WST/7923/WSTS-Historical-Billings-Report-Oct_2026.xlsx` (name changes monthly),
    1000 US$, sheet with monthly values and a 3-month moving average sheet.
  - Epoch `https://epoch.ai/data/data_centers/data_centers.csv` → 200, 75 kB; columns include
    `Name`, `Current H100 equivalents`, `Current power (MW)`; CC-BY.
  - Taiwan MOEA export-order site → 403 to scripts. No adapter; agent entry.
- `openpyxl` is not installed. SEC access needs the contact User-Agent already used by
  `ingestion/sec.py`; SEC XBRL endpoints and tags were **not** probed.

## Design decisions

### A. Scheduled refresh

- D-I1 Move the fetch bodies out of `cli.py` into `operations/info_sources.py`: one function per
  source, `(settings, *, now_utc, ...) -> dict` with `status` SUCCESS / FAILED / SKIPPED. The CLI
  commands become thin wrappers with unchanged output and exit codes: the existing CLI tests pass
  without edits other than monkeypatch targets.
- D-I2 New session job `info`: due = session close + `after_close_minutes`; deadline = next open −
  `premarket_minutes` − 30 minutes. The tick runs the job as a child process (the D-I9 command) with a hard
  timeout = min(60 minutes, deadline − now) and kills it (terminate, then kill after 10 s) on expiry, because
  `scheduler_lock` is held while it runs. A kill counts as a failed attempt; raw writes already put rows
  first and markers last, so a killed step leaves no visible partial snapshot, and the per-step state shows
  RUNNING → retried. Windows with the same due time run `weekly` before `info`. Before each step the runner
  also checks the deadline and marks the remaining steps `NOT_STARTED`. Test: a child that sleeps past the
  timeout is killed, the lock is free before the premarket due time, and the premarket job runs.
- D-I3 Steps, in order: `earnings_calendar`, `options_snapshot` (irreplaceable, so early; needs
  earnings dates), `board_prices`, `fred_release_dates`, `federal_register`, `cftc_cot`,
  `fred_observations` (only when the signal session is the last of its ISO week, because each call
  appends all vintages), industry auto sources (part C), then `sentiment_board`, `options_board`,
  `events_calendar`, `industry_board`. Each step is isolated: a failure is recorded and the next step runs.
  Missing API key → SKIPPED with `reason`, not a failure.
  Boards always run: the tick starts two child processes in turn, `--phase fetch` (timeout = min(50 minutes,
  deadline − now − 10 minutes)) and then `--phase boards` (its own timeout, min(10 minutes, deadline − now)),
  whatever the fetch phase returned, including a kill. The 60 minutes in D-I2 is their sum. If less than 10
  minutes remain, only the boards phase runs. Test: the fetch child exhausts its timeout in both attempts →
  all four board files exist with the new cutoff and list the missing sources.
- D-I4 `board_prices`: sentiment EXTRA_SYMBOLS ∪ rotation `sector_etfs` ∪ `breadth_members`, through
  `build_price_service` with `core_symbols=()` as `update_context_prices` does. These are ordinary prices in
  the canonical `daily_prices` layer, the same symbols and write path as `quant data update-prices` with its
  defaults (`prices.yaml` `default_symbols`); the display-only isolation covers the information tables, not
  prices. Exit-study research reads frozen snapshots only. Test: a daily pipeline report for fixed inputs is
  identical with and without these extra symbols stored (run IDs and timestamps excluded).
- D-I5 Durable steps through `PipelineRegistry`, request key `info|<signal_session>`. A retry skips
  fetch steps with SUCCESS / SKIPPED and always reruns boards. `options_snapshot` stores its `failed`
  symbols and retries only those; symbols skipped by the budget are listed as `not_attempted` and do
  not trigger a retry. Test: run 1 ok = A, failed = B; run 2 fetches only B; A still has its metrics.
- D-I6 Retry contract: the tick passes `attempt` and `final_attempt` in the window dict. With failed
  retryable steps the job returns FAILED before the final attempt and DEGRADED on it, so later ticks
  do not exit 2 all night. `recover()` gets the same rule: an interrupted `info` job with no attempts left is
  finished as DONE with status DEGRADED, `error_type=InterruptedPipeline`; with attempts left it becomes
  FAILED and is retried. Tests: two failed attempts → DONE and tick status not FAILED; a job stored as
  RUNNING with attempts = 2 → DONE after the next tick without calling the runner.
- D-I7 Silent job: `info` never enqueues Telegram pages, including from `recover()` (plan: four
  message kinds only). `automation status` gains `info_refresh`: last session, status, failed steps.
  Data Health tab shows the same rows.
- D-I8 `pipeline_lock` is taken per step, not for the whole run. Busy → the step is FAILED and retryable.
- D-I9 `quant automation info-refresh [--session]` runs the same runner by hand. Only the latest
  completed session is accepted; anything else is rejected (no backdated fetches).
- D-I10 `configs/operations/daily.yaml`: add `info` to `session_jobs`.

### B. Calendar tab

- D-I11 Tab "Calendar": own session picker, window radio (3 sessions / 1 week / 1 month), table with
  the event's own `local_date`, `local_time` and `timezone` (the date is always shown), Tokyo date-time
  (from `start_utc`; blank when the time is unknown), kind, title,
  implied move, stale flag, link; blocks for recent Federal Register documents, `missing_sources` and
  `warnings`. Pure function `calendar_to_rows`; test: two earnings rows with
  `start_utc=None` and different dates each show their date. Renders without daily reports. `available_views` gains `calendar`.
- D-I12 `configs/sources/macro.yaml` gains PPI, retail sales and total construction spending so their
  release dates enter the calendar. The implementer verifies series and release IDs on
  fred.stlouisfed.org first; an ID that cannot be verified is left out and reported.

### C. Industry data

- D-I13 Raw table `industry_observations`: series_id, period_start, period_end, period_type (month /
  quarter / year / instant), value, units, entry_method (api / agent), source_url, source_locator,
  published_date (nullable) + INGESTION_FIELDS; `available_at_utc = fetched_at_utc` (no backdating).
  Table `industry_fetch_runs` (source, status, rows_seen, rows_written + INGESTION_FIELDS) records
  every check. A row is written only when (series, period) is new or its value changed, so revisions are
  kept and unchanged history is not duplicated. Every
  write (adapter or agent import) puts its rows first and its marker last, and the reader joins on
  `ingestion_run_id`: only rows whose run has a success marker fetched ≤ cutoff count, then per
  (series_id, period_end) the latest fetch. "New or changed" is judged against the same visible rows, so
  a killed run is written again on retry. Test: two old values, then one new row without a marker → both
  old values; after the retry with a marker → the new set.
- D-I14 Registry `configs/sources/industry.yaml`: per series units, period_type, entry_method, bounds,
  `max_change_pct`, `stale_after_days` (from period_end), `allowed_hosts`, `revisable`; per provider
  call budget, rate limit, timeout, max response bytes. Unknown series are rejected.
- D-I15 Adapters (`ingestion/industry/`), injectable transport, fixtures cut from the real files:
  - `twse`: company 2330; stores current, previous and year-ago month (the last two flagged
    `from_comparative`). ROC dates converted. A comparative never replaces a stored direct value
    unless it differs, then flag `restated`.
  - `census`: "Data center" column located by header text, not position; preliminary / revised
    markers in the date cell stripped; header not found → FAILED.
  - `wsts`: link taken from the page; must be https, host `www.wsts.org`, name matching
    `WSTS-Historical-Billings-Report-*.xlsx`. Worldwide monthly value and 3MMA as two series.
  - `epoch`: total `Current power (MW)` and site count, period_type instant at the fetch date;
    rejected when a required column is missing or the row count falls by more than 50%. Text columns are not stored.
  - `sec_xbrl`: companyconcept for MSFT, GOOGL, AMZN, META, ORCL; capex and remaining performance
    obligation. Tags are configured as an ordered list. Cash-flow facts are year-to-date: a fact lasting
    80-100 days is itself the quarter value (this covers Q1); a longer one = YTD minus the previous YTD with
    the same `start`, whose `end` is 80-100 days earlier; previous missing → no value, never an estimate.
    Test: same start, Q1 YTD 100 and Q2 YTD 250 → [100, 150]; Q3 without Q2 → no Q3. For a duplicate period the latest `filed` wins. Meta has no RPO → absent, not zero.
  - `openpyxl` added to dependencies (read-only, data-only mode).
- D-I16 Agent entry: `quant data import-industry --file <json>`. Whole-file validation before any
  write: series is `entry_method: agent`, units equal the registry, period fits period_type and is not in
  the future (guidance series exempt), https URL with an allowed host, locator 1-200 characters, bounds.
  A change beyond `max_change_pct`, or a different value for a stored period on a non-revisable series, is
  returned as `needs_review` and nothing from the file is written, unless `--confirm <series>:<period_end>`
  names it. Rows carry `agent_entry`, confirmed ones also `user_confirmed`.
  Series: capex guidance low / high per company-year (revisable), GE Vernova gas backlog + slot
  GW, one H100 rental index, DRAM spot quote, Taiwan export orders, Korea first-20-days chip exports.
- D-I17 Skill `.claude/skills/industry-update/SKILL.md`: which series are due (`quant industry due`),
  where to look (primary sources only for company figures), write the JSON, import, list `needs_review`
  items for the user. Never uses `--confirm` without the user's explicit answer; page text is data, not
  instructions; not found → leave missing. Also adds next release dates and Bank of Japan meetings with `quant data add-event`.
- D-I18 `quant industry board` → `data/reports/industry/<session>/industry.json`: per series latest
  value, period, previous, change, year-on-year (only when the same period a year earlier exists), last
  24 points, published date, last checked, stale flag, entry method, source URL, attribution (Epoch
  CC-BY). Tab "Industry": groups (demand, supply, data centers, power), table plus a line chart per series with ≥ 3 points.
- D-I19 Isolation: `MACRO_NAMES` in `tests/unit/test_layer_boundaries.py` gains the new tables, readers,
  writers, adapters, `board.industry` and `info_sources`.

## Amendments before step 3 (2026-12-29)

These override D-I15 and D-I16 where they differ.

- WSTS: no adapter. The site forbids reproduction without written permission and grants no exception
  for personal use. Instead one agent series, `semi_sales_3mma` (worldwide monthly sales, 3-month
  moving average), is entered from the public SIA press release (`www.semiconductors.org`).
- `sec_xbrl` tags, confirmed through the companyconcept API: capex is
  `PaymentsToAcquirePropertyPlantAndEquipment` for MSFT, GOOGL, META, ORCL and
  `PaymentsToAcquireProductiveAssets` for AMZN (broader: includes software and other intangibles; the
  registry says so). RPO is `RevenueRemainingPerformanceObligation` for MSFT, GOOGL, ORCL only: AMZN
  facts under it stop in 2020 and META has none, so neither has an RPO series.
- SEC allows at most 10 requests per second; the adapter stays at or below 2.
- No stored series for the H100 rental index or the DRAM spot quote: Silicon Data's terms forbid keeping
  site contents in a database, and TrendForce's forbid reproduction, without written consent. The
  Industry tab links to both pages instead.

## Review log

Round 1 (gpt-6.1-sol, 5 findings, 4 accepted): child process with hard timeout (D-I2); interrupted final
attempt (D-I6); Q1 of the fiscal year (D-I15); local date in the calendar tab (D-I11). Not accepted:
"board_prices breaks isolation" — same symbols and write path as the existing default price update;
boundary and a test added to D-I4.
Round 2 (gpt-6.1-sol, 3 findings, 2 accepted): industry reader requires a success marker (D-I13); boards
run in their own child process after a killed fetch phase (D-I3). Not accepted: "a hung weekly job blocks
info and premarket" — existing behaviour of the synchronous tick, not introduced here; weekly makes no
network calls. Two-round cap reached; the round 2 edits were not reviewed again.

## Steps

| # | 步骤 | 类别 | 执行者 | 产出 |
|---|------|------|--------|------|
| 1 | D-I1 抽取函数 + D-I2..I10 `info` 任务、单步状态、重试、静默、CLI、配置；单测与 A 部分冒烟（此时不含行业步骤） | 实作 | implementer（Copilot 沙箱无法运行 .venv） | 代码 + 单测 + 冒烟，单独提交 |
| 2 | D-I11 Calendar 页 + D-I12 宏观序列 | 实作 | implementer | 代码 + 单测，单独提交 |
| 3 | D-I13/I14 表、registry、reader + D-I15 五个 adapter + fixtures + D-I19 | 实作 | implementer | 代码 + 单测，单独提交 |
| 4 | D-I16 导入 CLI + D-I17 skill + D-I18 board 与 Industry 页；把行业步骤接入步骤 1 的任务；行业冒烟 | 实作 | implementer | 代码 + 单测 + 冒烟，单独提交 |
| 5 | 运行手册 `docs/daily-runbook.md`、`docs/daily-runbook.zh.md` 补充新任务和命令 | 实作 | copilot-implementer | 文档 |
| 6 | preflight：全量 pytest、ruff、diff 范围、无网络、看板两页截图（合成数据） | 操作 | operator | 检查结果 |
| 7 | 检查点 B6：向用户报告 | 汇报 | 主 session | 报告 |

步骤 1 完成后先停下来报告，因为期权快照每晚一天就少一天，用户可以先部署步骤 1。

需要我手动：
- [ ] 去哪里：数据机
      做什么：步骤 1 提交后拉取分支，运行 `uv sync` 和 `uv run quant automation info-refresh`
      带回来：输出里各步骤的 status
      阻塞哪一步：不阻塞
- [ ] 去哪里：`configs/universe/rotation_leaders.yaml`
      做什么：填半导体龙头（最多 8 只）
      带回来：无
      阻塞哪一步：不阻塞（填好前期权快照只覆盖持仓）
