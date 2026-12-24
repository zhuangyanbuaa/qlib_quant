# Track B1.3 — Federal Register, upcoming earnings, option expirations, events calendar

Sub-plan of `2026-12-12-conservative-rotation.md` (B1), follows `2026-12-20-b1-macro-events.md`
(B1.1/B1.2 done, uncommitted). Status: v2 (2026-12-20), cross-review rounds 1-2 absorbed (5/5 accepted, see Review log). Display and
forward log only: no rule, gate, backtest or Track A module reads any of it (the D-B13 name scan
is extended). B2-B5 out of scope.

目标：把 BIS / 半导体相关的 Federal Register 文件、未来财报日、月度期权到期日与 B1.1/B1.2 的数据合并成
`quant events calendar` 输出（JSON + .ics），每行带来源、抓取时间和时区。
完成标准：`.venv/bin/python -m pytest -q` 除已知 libomp 环境失败外全部通过；`ruff check .` 无告警；
冒烟 `tests/integration/test_events_calendar_smoke.py`（fixtures → adapters → raw Parquet → views →
`events calendar` → calendar.json + calendar.ics）通过；测试不发外部请求。

## Facts (verified 2026-12-20 unless marked)

- Federal Register `GET https://www.federalregister.gov/api/v1/documents.json`: no key needed (200
  without key, tested); params `conditions[agencies][]`, `conditions[term]`,
  `conditions[publication_date][gte]`, `conditions[type][]`, `per_page`, `order=newest`,
  `fields[]`; response `count`, `total_pages`, `next_page_url` (cursor based), results with
  `document_number`, `title`, `type`, `abstract`, `html_url`, `pdf_url`, `publication_date`,
  `agencies[]`. BIS slug `industry-and-security-bureau` (id 241). per_page 1000 accepted, 5000
  rejected; documented limit and rate limit **unverified** (docs behind CAPTCHA).
  Live-tested 2026-12-20: `conditions[type][]` codes `RULE` / `PRORULE` / `NOTICE` / `PRESDOCU`
  accepted (response `type` values "Rule", "Proposed Rule", "Notice", "Presidential Document");
  an invalid code returns 200 with `count: 0` (silent), so the config loader validates codes
  against that enum. `agencies[]` items carry `slug`, `id`, `parent_id`; BIS documents also list
  `commerce-department`. `order=oldest` accepted (ascending).
- Alpha Vantage `EARNINGS_CALENDAR`: `horizon` 3month (default) / 6month / 12month, optional
  `symbol`, CSV columns `symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay`
  (`timeOfTheDay` may be empty). Free tier 25 requests/day.
- Repo budgets are keyed by `(provider, day_utc)` (`ingestion/budgets.py`); the news adapter uses
  provider `alpha_vantage_news` with `daily_call_budget: 25` (`configs/sources/news.yaml`).
- Blackout (`storage/events.py:194` `earnings_blackout`) reads SEC company events and
  `raw/earnings_schedule`; callers `decision/panic_scan.py`, `backtest/panic_report.py`.
- Exchange calendar: `exchange_calendars` XNYS, cached in `storage/events.py` for 2006-2030.
- Monthly options expire on the third Friday; the holiday rule (expire on the preceding session)
  is verified only for Cboe weeklys; the monthly rule is **unverified** and is labelled so in the
  output. Cboe holiday page: 2026-06-19 (Juneteenth, a third Friday) is closed.

## Design decisions

- D-C1 Federal Register adapter `ingestion/federal_register.py`, config
  `configs/sources/federal_register.yaml` with two queries: (a) agency
  `industry-and-security-bureau`, all document types; (b) `conditions[term]` from a config list
  (`semiconductor`, `export controls`, `tariff semiconductor`), types Rule / Proposed Rule /
  Presidential Document. `per_page: 1000` (accepted in a live test), `order=oldest` (unverified;
  the fake transport asserts it), `calls_per_minute: 10`, `daily_call_budget: 30`, via
  `build_guard`; lookback `publication_date >= max stored publication_date for that query - 7 days`
  (first run: 365 days). Each page is written as soon as it arrives (raw stays append-only;
  documents are independent facts, so a partial run is valid data) and the next run resumes from
  the stored maximum. Test: `count=3100` with `per_page=100` and a real `SQLiteDailyCallBudget(30)`
  over two simulated UTC days → day 1 stores 30 pages, day 2 resumes and finishes.
  Pagination follows `next_page_url` only when its host is `www.federalregister.gov` and the path
  is `/api/v1/documents.json`; otherwise the fetch fails (response text is untrusted). Table `federal_register_documents`: document_number,
  publication_date, title, type, abstract (nullable), html_url, pdf_url (nullable), agency_slugs
  (list), matched_query + INGESTION_FIELDS; `source="federal_register"`,
  `source_version="federal-register-v1"`; `available_at_utc` = publication_date 06:00
  America/New_York (daily issue), flag `inferred`. The view keeps every fetched row (no global
  dedupe). Reader, per `document_number` among rows with `available_at_utc <= cutoff`: the row
  with the latest `fetched_at_utc <= cutoff`; if none was fetched by the cutoff (backfill), the
  earliest fetched row. Test: fetch on 12-17 with title A, fetch on 12-20 with revised title B,
  both available 12-17 06:00 NY → cutoff 12-18 returns A, cutoff 12-21 returns B; a document first
  fetched on 12-20 is returned for cutoff 12-18 from its earliest fetch. Titles and abstracts are stored as data only,
  never followed.
- D-C2 Upcoming earnings `ingestion/earnings_calendar.py`: one call `EARNINGS_CALENDAR
  horizon=3month` without symbol, rows filtered to the configured symbols (holdings + configured
  universe files). Budget: a call is charged to provider `alpha_vantage_news` (shares the 25/day
  with news; no key rename, so today's counts stay valid) **and** to provider
  `alpha_vantage_earnings` with `daily_call_budget: 1`; both must allow it before the request.
  Snapshot tables like D-B10: `earnings_calendar_fetches` (row_count + INGESTION_FIELDS) and
  `earnings_calendar_upcoming` (symbol, name, report_date, fiscal_date_ending, estimate nullable,
  currency, time_of_day nullable + INGESTION_FIELDS); `available_at_utc = fetched_at_utc`;
  reader returns the latest successful fetch ≤ cutoff. It never writes `earnings_schedule`.
  Tests: the name scan covers `storage/events.py`, `decision/`, `backtest/`, `strategy/`,
  `features/` for `earnings_calendar_upcoming` / its reader; `earnings_blackout` output is
  unchanged when the upcoming table holds a date inside the blackout window.
- D-C3 Option expirations `events/expirations.py`, pure: for each month, the third Friday; if it
  is not an XNYS session, the preceding session. Raises outside the cached calendar range instead
  of guessing. Rows carry `rule="third_friday_prev_session"` and `rule_verified=false`. Tests:
  2026-06 → 2026-06-18 (Juneteenth); 2026-04 → 2026-04-17; a regular month.
- D-C4 `quant events calendar [--as-of ISO-UTC]`: cutoff = `--as-of`, default the run time
  (now, UTC), so data fetched or entered after the close is included; the report session = the
  latest XNYS session whose close is ≤ cutoff (exchange calendar + IANA timezone, never a fixed
  clock time), used for the output path and the window anchor. The cutoff is written into the
  JSON. Test: now frozen at 2026-12-18T22:00Z, a FRED snapshot, an earnings snapshot and a manual
  event written at 21:30Z all appear; with `--as-of 2026-12-18T21:00:00Z` they do not. Reads, as
  of the cutoff: FRED release dates (D-B10), FOMC (sha256 + verified_at), manual events,
  Federal Register documents published in the last 7 sessions (a "recent" block, not
  windowed), upcoming earnings, option expirations. Windows: next 3 sessions, 1 week, 1 month
  (calendar days from the session date). Every row: kind, title, start local time, timezone,
  start UTC, source, source_version, fetched_at_utc (or config sha256 for FOMC / computed for
  expirations), stale flag (fetch older than `stale_after_days` per source). Writes
  `data/reports/events/<session>/calendar.json` and `calendar.ics` (RFC 5545, one VEVENT per row,
  stable UID `<kind>-<source key>@quant-system`; timed events use `DTSTART` in UTC, events without
  a known time are all-day with `DTSTART;VALUE=DATE:YYYYMMDD` in the event's local date). Test:
  `report_date=2026-12-21, time_of_day=null` → `DTSTART;VALUE=DATE:20261221`.
  FOMC has no stored history (the YAML is the current version; git holds old ones): when the
  file's `verified_at` is after the cutoff, FOMC rows carry `known_after_cutoff=true` and the JSON
  lists a warning, so a historical `--as-of` never silently presents later knowledge as known.
  Missing source data shows as a `missing_sources` list, not an error. Output files are not
  committed (`data/` is ignored; verify).
- D-C5 Isolation: new views registered only in `refresh_macro_views()` (or a sibling
  `refresh_event_views()` called by the calendar command only); the D-B13 scan list gains the new
  reader names, view names and `events.calendar`.

## Steps

| # | 步骤 | 类别 | 执行者 | 产出 |
|---|------|------|--------|------|
| 1 | C1 Federal Register adapter + 表/view/reader + CLI `quant data federal-register`；测试：假 transport 断言参数、cursor 翻页、恶意 next_page_url 拒绝、部分页失败不记录、去重、推断时间 | 实作 | implementer（Copilot 沙箱无法运行 .venv） | 代码 + 单测 |
| 2 | C3 期权到期日纯函数 + 测试（与 1 并行，只动 events/expirations.py 和其测试） | 实作 | implementer | 代码 + 单测 |
| 3 | C2 upcoming earnings adapter + 双预算 + 快照表 + CLI `quant data earnings-calendar`；blackout 隔离测试 | 实作 | implementer | 代码 + 单测 |
| 4 | C4 `quant events calendar`（JSON + .ics）+ C5 隔离扫描 + 冒烟 | 实作 | implementer | 代码 + 单测 + 冒烟 |
| 5 | preflight：全量 pytest、ruff、diff 范围、无网络 | 操作 | operator | 检查结果 |
| 6 | 检查点 B1.3：向用户报告 | 汇报 | 主 session | 报告 |

## Review log

Round 1 (gpt-6.1-sol, 2 findings, both accepted): default cutoff = run time, not session close
(D-C4); Federal Register reader picks per document the fetch known at the cutoff (D-C1).
Round 2 (gpt-6.1-sol, 3 findings, all accepted): budget-exhausting first fetch → per_page 1000,
oldest-first, per-page writes and resume (D-C1); FOMC `known_after_cutoff` flag (D-C4); RFC 5545
all-day `VALUE=DATE` (D-C4).

Not in this plan: the descriptive "before major release" study, `/event-brief` (B2), dashboard
tabs, B3-B5.

需要我手动：
- [ ] 去哪里：数据机
      做什么：B1.3 完成后运行 `quant data federal-register`、`quant data earnings-calendar`、`quant events calendar`
      带回来：calendar.json 的 missing_sources 与各窗口行数
      阻塞哪一步：不阻塞
