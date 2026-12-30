# Stamp raw data when it arrives

Status: v3 (2026-12-30), cross-review rounds 1-2 absorbed (see Review log). Base: `dev` `de370f6`.

目标：以抓取时间作为可用时间的数据（价格修订、期权、CFTC、财报日历、FRED 发布日），改为记收到响应之后的时间；所有抓取时间同样改正。顺带修复 B6 审查遗留的两个小问题。
不在目标内：普通日线的可用时间仍是名义值（收盘后 30 分钟），见 Facts。
完成标准：`.venv/bin/python -m pytest -q` 除已知 libomp 失败（`test_ranking_baseline_workflow_writes_registry`）外全部通过；`.venv/bin/ruff check .` 无告警；下列每条 D 都有先失败后通过的测试；测试不联网。

## Facts (checked on `de370f6`)

- `PriceUpdateService.run` (`ingestion/prices.py`) takes one `started_at` before the provider calls. It is
  written as `fetched_at_utc` of every bar (:422) and as `available_at_utc` of revisions (`_apply_write_rules`).
  A normal new bar has `available_at_utc` = session close + 30 minutes. This is nominal by design and must
  stay: scans, features and backtests cut off at exactly that time (`clock.available_at_utc(session)`), while
  the daily job starts 60 minutes after the close, so arrival-time bars would be invisible to their own scan.
- A revision stamped at the start of a run at close + 60 is already invisible to that session's scan. The
  change alters what a scan or backtest sees only when a session's cutoff lies between start and arrival.
  Then the old result used data that had not arrived, and the new one is the correct one.
- `ingestion/snapshots.py` (`create_price_snapshot`) bypasses `run`: it calls `_fetch_batches` and
  `_to_records` itself, and writes `started_at` as the manifest's `fetched_at`, which `backtest/data_gate.py`
  uses as its cutoff.
- `run_portfolio_risk_workflow` and `pretrade._close` query with `cutoff_utc=now`. The daily pipeline passes
  the run's start time to portfolio risk (`operations/pipeline.py`, `portfolio_risk` stage). Today a revision
  has `available_at_utc` = that same start time and is just visible. **If only the price service changes,
  a split refresh made in the run becomes invisible to portfolio risk, which then reports
  `split_basis_mismatch`.**
- The pipeline always passes `now_utc=now` to the price service, also in live mode. A service that treats
  `now_utc` as a fixed clock would keep the defect.
- Same defect, stamped with a time taken before the request: `ingestion/options.py`, `cftc_cot.py`,
  `earnings_calendar.py`, `fred.py` release dates. In FRED observations and Federal Register only
  `fetched_at_utc` is early (`available_at_utc` is the publication time).
- Already correct: `intraday.py`, `market_context.py`, `cik_map.py`, `industry/service.py`.
- Option rows are joined to their marker by run ID, symbol and `quote_session`, not by time.
- `source_version` is displayed, never compared.

## Design

- D1 `PriceUpdateService.run(..., clock=None)`. `now_utc` keeps its meaning: run start, expected session,
  lifecycle cutoff, incomplete-session check. `clock` gives the arrival time; default: `now_utc` if it was
  given, else the real time. Read it once after each fetch phase (provider batches, split refresh), when all
  batches of the phase have returned. Use it for `fetched_at_utc` of the bars and `available_at_utc` of
  revisions. Nominal availability of normal bars does not change.
  `create_price_snapshot` does the same: bars and manifest `fetched_at` share one time read after its
  batches return. Snapshots already written keep their manifest.
- D2 Pipeline: pass a real clock to all price calls when `now_utc` was not injected, a fixed one otherwise.
  The `portfolio_risk` stage uses a time read when the stage starts (injected time in tests), so it sees
  revisions from the same run. `info_sources.board_prices` passes the job clock too.
- D3 Adapters take `clock: Callable[[], datetime]` instead of `fetched_at_utc` and stamp after the response:
  CFTC and Federal Register per page; FRED series and release dates once after the last page; earnings after
  its one response. "Not yet released" checks use the same arrival time.
- D4 Options: read the clock once per symbol, after its last chain; its rows and marker share that time.
  `quote_session`, `intraday` and expiry selection keep using the start time, so the retry logic
  (`options_retry_symbols`) is unaffected. Failed symbols: marker time read when the failure is recorded.
- D5 `info_sources` functions accept `clock` (as `industry_fetch` does); `info_refresh` passes the job clock
  instead of a time. `resume_since` keeps using the time before the request.
- D6 Bump versions: `options-2`, `cftc-cot-tff-v2`, `av-earnings-calendar-v2`, `fred-release-dates-v2`,
  `fred-alfred-v2`, `federal-register-v2`. The price provider version is unchanged: its adapter does not
  change, the service does the stamping.
- D7 SEC capex, two filings on one day: rank by (filed, form ends with `/A`, reported before derived), and
  use (filed, amended, accession) to pick versions and the prior cumulative fact. Accession numbers alone do
  not order filings from different filer agents. Version `sec-companyconcept-v3`.
- D8 `info` job: one SQLite transaction reserves the attempt, sets the board steps to `NOT_STARTED` and sets the
  run to `RUNNING` with an empty summary. The schedule and pipeline tables are in the same
  `operations.sqlite`, so either all of it happens or none. `_reset_boards` leaves `run_info_job`.
  Recovery closes the run after every interrupted attempt: `FAILED` when attempts remain, `DEGRADED` on the
  last one, both with the computed `failed_steps`. No run stays `RUNNING` past its deadline.

Not changed: rows already stored (raw data is append-only; their times are early by at most one run); news,
whose availability is the publication time by design; strategy rules and cutoffs.

## Tests

- T1 A clock that moves during the provider call: a query with a cutoff between start and arrival sees no
  revision; a query at arrival does. Same for each adapter in D3 and D4 with its fake transport.
- T2 Daily pipeline without an injected time, a split refresh inside the run: portfolio risk sees the
  refreshed history and has no `split_basis_mismatch`. It must fail when D1 is applied without D2.
- T3 `load_feature_history` / scan: identical output when no session cutoff lies between start and arrival
  (including the normal run at close + 60); when one does (start 21:29, arrival 21:31, cutoff 21:30 UTC), the
  scan reads the old version of the revised bar.
- T4 Options: two symbols get different arrival times, each marker is not earlier than its rows, and a retry
  after a kill still skips a symbol already stored. Snapshot: bars and manifest carry the arrival time, and
  the data gate still finds raw versions fetched before it.
- T5 Same-day 10-Q/A gives 170. A crash right after the reservation: the status lists all four boards both
  before and after recovery, and exactly one attempt is spent. An error inside the transaction changes
  nothing. A first attempt interrupted just before the deadline ends as `FAILED`, not `RUNNING`.

## Steps

| # | 步骤 | 类别 | 执行者 | 产出 |
|---|------|------|--------|------|
| 1 | D1、D2 及 T1（价格）、T2、T3、T4（快照） | 实作 | implementer | 价格服务、研究快照与日报管线 |
| 2 | D3–D6 及 T1（其余）、T4（期权） | 实作 | implementer | 五个抓取源与 info 作业 |
| 3 | D7、D8 及 T5 | 实作 | implementer | 两个遗留问题 |
| 4 | 全量测试（分组并行）、ruff | 操作 | operator | 实际数字 |
| 5 | PR 审查门，最多三轮 | 审查 | reviewer-runner | 审查记录 |

实作直接用 implementer：工作树在 `/private/tmp`，Copilot 沙箱读不到。

需要我手动：
- [ ] 去哪里：对话
      做什么：确认 plan 后开始实作；完成后是否推送到 dev
      带回来：同意或修改意见
      阻塞哪一步：1

## Review log

Round 1 (gpt-6.1-sol), 5 findings, 4 accepted, 1 partly:
- Normal bars keep a nominal availability: design unchanged (arrival time would hide each session's bars from
  its own scan); the goal now says so.
- Revisions that cross a cutoff do change scan output: accepted; Facts and T3 corrected.
- `create_price_snapshot` bypasses the service: accepted, added to D1 and T4.
- Recomputing `quote_session` breaks the options retry: accepted, D4 keeps the start time for it.
- Resetting board steps alone leaves the old summary visible: accepted, D8 also reopens the run.

Round 2 (gpt-6.1-sol), 2 findings, both accepted:
- Reset and reopen were separate commits: D8 is now one transaction together with the reservation.
- An interruption before the reservation could leave the run `RUNNING` for good after the deadline: the
  transaction removes that window, and recovery now closes the run after every interrupted attempt.
