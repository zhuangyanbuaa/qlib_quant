# Track B1 — Macro and event data (sub-plan of 2026-12-12-conservative-rotation.md)

Status: v2 (2026-12-20), cross-review rounds 1-2 absorbed (8/8 findings accepted, see `## Review log`).
Scope: B1 only. B1 is display and forward log only: **no rule, gate, backtest, or Track A module
may import or read it** (enforced by D-B13). B2-B5 are out of scope. Report after B1.1 and B1.2.

目标：FRED/ALFRED 宏观数据按时点（vintage）入库可查，并具备发布日历、FOMC 日历和手动半导体事件录入。
完成标准：`python -m pytest` 全部通过（基线数在步骤 0 记录，新增测试只增不减）；`ruff check` 无新告警；
集成冒烟 `tests/integration/test_macro_smoke.py`（fixture → adapter → raw Parquet → DuckDB view →
cutoff reader → JSON）通过；不发外部请求（测试用注入的假 transport）。

## Design decisions (reviewable)

- D-B1 Series and releases live in `configs/sources/macro.yaml`: series_id, FRED release_id,
  release local time, IANA timezone (`America/New_York`), units, `stale_after_days`. The config
  records the verification date and URLs. Verified 2026-12-20:
  - release_id GDP=53, CPIAUCSL=10, PCEPILFE=54, PAYEMS=50, UNRATE=50, DFII10=18
    (fred.stlouisfed.org/series/<id>).
  - BLS CPI and Employment Situation 08:30 ET (bls.gov/schedule/news_release); BEA GDP and
    Personal Income and Outlays 08:30 (bea.gov/news/schedule); H.15 4:15 p.m. ET weekdays
    (federalreserve.gov/releases/h15). Historical PCE release time varied; 08:30 is used and the
    row is flagged `inferred` anyway.
- D-B2 Fetch: `fred/series/observations` with `realtime_start=1776-07-04`,
  `realtime_end=9999-12-31` (all vintages, verified on realtime_period.html), `output_type=1`
  (observations by real-time period), `file_type=json`, paginated by `limit` (max 100000) /
  `offset`. Each returned row is one vintage: `released_at_utc` = `realtime_start` date at the
  configured local release time, converted to UTC via `zoneinfo`.
  `available_at_utc = released_at_utc`; flags `["inferred"]`. The fake transport in tests
  asserts the request path and parameters, it does not return a fixture for any request.
- D-B3 First-vintage floor: rows whose `realtime_start` equals the series' earliest vintage date
  also get flag `alfred_first_vintage` (availability later than the true first release:
  conservative).
- D-B4 Missing values: FRED's `"."` (and any non-numeric value) IS written as a vintage with
  `value = null` and flag `missing_value`, because a later vintage can withdraw a value; dropping
  it would let the old value leak into later cutoffs. `MACRO_OBSERVATION_SCHEMA.value` becomes
  nullable and the schema gains `realtime_end` (date, nullable; FRED `9999-12-31` stored as
  null); schema_version bumped (the table has no writer or data today).
  `storage/parquet.py::_canonicalize_table` today rejects nulls in every column; it is changed to
  reject nulls only in fields declared `nullable=False`, with tests that keep the rejection for
  non-nullable columns of existing schemas and accept nulls in nullable ones. Rows with
  `released_at_utc > fetched_at_utc` are not written (`IngestionMetadata` requires
  fetched ≥ available); their count goes to the run summary.
- D-B5 Dedupe key (`series_id`, `observation_date`, `released_at_utc`). Raw stays append-only
  (re-fetch appends); the view keeps one row per key, latest `fetched_at_utc`, then filename.
- D-B6 Reader `query_macro_observations(*, cutoff_utc, series_ids=None)`: rows with
  `available_at_utc <= cutoff`, then per (`series_id`, `observation_date`) the row with the
  largest `released_at_utc` (value may be null, see D-B4). It does **not** filter on
  `fetched_at_utc`: ALFRED vintages are archived historical records, so a 2026 backfill
  legitimately reconstructs 2015 knowledge. This differs from `query_market_observations` on
  purpose; a docstring and a test document it.
- D-B7 `is_stale`: always False on written rows. Freshness is a reader-side output: `macro-latest`
  JSON reports, per series, the latest `released_at_utc` and `stale=true` when no new vintage
  appeared within the series' `stale_after_days`.
- D-B8 Budgets: FRED documents 120 requests/minute (429 above; fred/errors.html). Config
  `calls_per_minute: 60`, `daily_call_budget: 200`, backoff via existing `ProviderGuard` /
  `SQLiteDailyCallBudget` (`ingestion/reliability.py`, `ingestion/budgets.py`,
  `ingestion/factory.py:build_guard`). No retry loop beyond the guard.
- D-B9 `source="fred"`, `source_version="fred-alfred-v1"`. Any later adapter behavior change bumps
  it with fixture tests (AGENTS.md).
- D-B10 Release calendar (B1.2): `fred/release/dates` (singular, per `release_id`) with
  `include_release_dates_with_no_data=true` (future scheduled dates included; verified),
  paginated by `limit` / `offset` until `count` is reached; a fetch is recorded as successful only
  after every page arrived (test: page 1 `count=3, limit=2`, page 2 requested with `offset=2`,
  snapshot holds all 3 dates; a failed page 2 records no fetch). Two tables:
  `macro_release_fetches` (one row per successful fetch: release_id, row_count +
  INGESTION_FIELDS, i.e. source, source_version, fetched/available times, run ID, is_stale,
  quality_flags — so empty snapshots keep full provenance) and `macro_release_dates`
  (release_id, release_name, release_date, local time, timezone, scheduled_at_utc +
  INGESTION_FIELDS). Reader: per release_id, the latest successful fetch with
  `fetched_at_utc <= cutoff`, then exactly that run's date rows (snapshot semantics).
  `available_at_utc = fetched_at_utc`. Tests: fetch 1 has 2027-01-10, fetch 2 only 2027-01-12 →
  a cutoff after fetch 2 returns only 01-12, a cutoff between them only 01-10; fetch 3 empty →
  nothing for that release.
- D-B11 `configs/events/fomc.yaml`: per year the scheduled meetings (second day = statement day,
  14:00 America/New_York, verified on the 2026-12-09 press release), `sep` flag, `verified_at`,
  `source_url`. Verified 2026-12-20 on federalreserve.gov/monetarypolicy/fomccalendars.htm:
  2026: 1/27-28, 3/17-18*, 4/28-29, 6/16-17*, 7/28-29, 9/15-16*, 10/27-28, 12/8-9*;
  2027: 1/26-27, 3/16-17*, 4/27-28, 6/8-9*, 7/27-28, 9/14-15*, 10/26-27, 11/16-17* (* = SEP).
  Loader validates: sorted, unique, IANA timezone, year coverage; missing next year → warning in
  the output, not an error. Versions live in git; every output that uses the file records its
  sha256 and `verified_at`.
- D-B12 Manual events: new table `manual_events` (event_id uuid, event_type enum
  {korea_exports, tsmc_monthly_revenue, sia_monthly_sales, other}, event_date, local_time
  nullable, timezone, title, source_url, note + INGESTION_FIELDS; `source="manual"`,
  `source_version="manual-events-v1"`, flag `manual_entry`, `available_at_utc = fetched_at_utc`
  = entry time). CLI `quant data add-event` modelled on `data add-earnings-date`. Text fields are
  stored as data only.
- D-B13 Isolation from Track A: macro / release / manual-event views are registered by a separate
  `refresh_macro_views()`, never called from the existing `refresh_views()`, so a missing or
  corrupt macro Parquet cannot break scans or backtests. A test scans the source of `strategy/`,
  `features/`, `backtest/`, `decision/` for `query_macro_observations`,
  `query_macro_release_dates`, `query_manual_events`, `refresh_macro_views` and the macro view
  names, and fails on any hit. Test: a corrupt macro Parquet in the tmp data dir does not affect
  `refresh_views()`.

## Steps

| # | 步骤 | 类别 | 执行者 | 产出 |
|---|------|------|--------|------|
| 0 | 记录基线：`python -m pytest -q` 通过数、`ruff check` 结果 | 操作 | copilot-operator → operator | 基线数字 |
| 1 | 核实外部事实（已完成 2026-12-20，写入 D-B1/D-B2/D-B10/D-B11） | 调查 | copilot-explorer → Explore | 核实表 |
| 2 | B1.1a：`settings.fred_api_key`（SecretStr，`QUANT_FRED_API_KEY`）、`.env.example` 占位、`configs/sources/macro.yaml`、`ingestion/fred.py`（可注入 transport、分页、解析、推断时间、标记、缺值写 null、预算/退避），手写 fixture `tests/fixtures/fred/`（多 vintage、`.` 撤回、分页两页）；D-B13 隔离测试 | 实作 | copilot-implementer（退回 implementer） | 代码 + 单测 |
| 3 | B1.1b：schema 修订（D-B4）、`MacroObservation` 模型、`parquet.write_macro_observations`、`refresh_macro_views()` 与 view、`query_macro_observations`；CLI `quant data fred-backfill --series ...`（无 key 时清晰报错、不重试）和 `quant data macro-latest --cutoff --json`；测试：多 vintage 按 cutoff 选对、`.` 撤回、cutoff 早于首个 vintage 返回空、重复抓取去重、未来 vintage 不写入、标记、截断测试、损坏 macro Parquet 不影响 `refresh_views()`、冒烟 | 实作 | copilot-implementer（退回 implementer） | 代码 + 单测 + 冒烟 |
| 4 | preflight：全量 pytest、ruff check、确认 diff 范围与无网络调用 | 操作 | copilot-operator → operator | 检查结果 |
| 5 | 检查点 B1.1：汇总进度 | 汇报 | 主 session | 报告 |
| 6 | B1.2a：release dates（D-B10）表/view/reader、CLI `quant data fred-release-dates`；改期与空快照测试 | 实作 | copilot-implementer（退回 implementer） | 代码 + 单测 |
| 7 | B1.2b：`configs/events/fomc.yaml` + loader + 校验测试 | 实作 | copilot-implementer（退回 implementer） | 配置 + 单测 |
| 8 | B1.2c：`manual_events` 表/view/reader + `quant data add-event`；测试：CliRunner 录入、枚举校验、时区校验、append-only、cutoff 读取 | 实作 | copilot-implementer（退回 implementer） | 代码 + 单测 |
| 9 | preflight：同步骤 4，加 B1.2 冒烟 | 操作 | copilot-operator → operator | 检查结果 |
| 10 | 检查点 B1.2：向用户报告 | 汇报 | 主 session | 报告 |
| 11 | B1.3 评估（不写代码）：Federal Register、`earnings_calendar_upcoming`、期权到期日、`quant events calendar`（JSON + .ics），输出子 plan 草案 | 调查 | copilot-explorer → Explore | 子 plan 草案 |

## Review log

Round 1 (gpt-6.1-sol, 5 findings, all accepted): singular `release/dates` endpoint (D-B10);
`"."` withdrawals + `realtime_end` (D-B4); release-date snapshot semantics with empty fetches
(D-B10); isolation beyond imports (D-B13); FOMC file traceability (D-B11).
Round 2 (gpt-6.1-sol, 3 findings, all accepted): Parquet writer rejects all nulls (D-B4);
release/dates pagination (D-B10); provenance fields on `macro_release_fetches` (D-B10).

Not in this plan: the descriptive "before major release" study (needs R2/R3 signals), dashboard
tabs, B2-B5.

需要我手动：
- [ ] 去哪里：本机 `.env`
      做什么：写入 `QUANT_FRED_API_KEY=<你的 key>`（https://fred.stlouisfed.org/docs/api/api_key.html 免费申请）
      带回来：只需告诉我「已设置」，不要贴 key
      阻塞哪一步：不阻塞（测试只用 fixture）
- [ ] 去哪里：数据机
      做什么：B1.1 完成后运行 `quant data fred-backfill`，再运行 `quant data macro-latest --cutoff 2026-12-19T00:00:00Z --json`
      带回来：两条命令的摘要输出（行数、各序列最新 vintage）
      阻塞哪一步：不阻塞 B1.2
