# Daily Workbench

Phase 6 turns the project into a daily manual-trading workbench. The system still
does not place broker orders.

For the day-to-day command sequence, use
[`docs/daily-runbook.md`](daily-runbook.md) or the Chinese version
[`docs/daily-runbook.zh.md`](daily-runbook.zh.md). This file describes the
individual workbench components in more detail.

## Record manual fills

```bash
quant journal add-fill \
  --symbol NVDA \
  --side BUY \
  --quantity 10 \
  --price 120.50 \
  --stop-price 112.00 \
  --target-price 138.00 \
  --fill-time 2026-07-27T13:30:00+00:00
```

Show reconstructed holdings:

```bash
quant journal positions
```

## Check exits

```bash
quant decision positions --date 2026-07-24
```

The position check writes JSON, CSV, Markdown, and HTML under
`data/reports/daily/<date>/<run_id>/`. Actions are decision-support labels:
`HOLD`, `EXIT_STOP`, `EXIT_TARGET`, `EXIT_TIME`, `DEFENSIVE_ROTATION`, or
`REVIEW_MISSING_PLAN`.

If a split happens after a holding was recorded, the position check returns
`REVIEW_MISSING_PLAN` (`split_since_recorded:<date>`) and the portfolio risk
worksheet is `BLOCKED`. Share counts are never converted automatically. Always
record the SELL first, then the BUY: the other order is accepted but leaves a
wrong mixed position, and fills cannot be deleted.

1. SELL: the quantity and average cost currently shown by `quant journal positions`.
2. BUY: the share count now in the broker account, priced at the old average cost
   divided by the split ratio, **not** the market price, so that both amounts
   match (otherwise P&L and portfolio-risk cash are wrong). Enter `--stop-price`
   and `--target-price` again, also divided by the ratio, and `--signal-id`.

Example, 20-for-1: you hold 100 shares at 800 with stop 700. Record SELL 100 @
800, then BUY 2000 @ 40 with stop 35.

Set both `--fill-time` values to the market open of the split session. If fills
dated on or after the split day are already recorded, use the open of the session
after the last of them instead; the broker's current count is then the right BUY
quantity. If a post-split sale is not recorded yet, do the steps above first (BUY
the share count right after the split, before that sale), then record the sale.
An oversized SELL is refused, and the message does not mention splits.

If post-split fills were already recorded, the two amounts no longer match:
afterwards set `QUANT_PORTFOLIO_CASH` to the broker's cash and
`QUANT_PORTFOLIO_CASH_AS_OF` to the date of these two fills or later. P&L on the
fills already recorded stays inexact. If they include a BUY, use the broker's
cost price for the new BUY. If the journal shows no position but the broker
still holds shares, skip the SELL and record only the BUY.

The holding period restarts on the new fill date, and the weekly report counts
both fills. A fill entered on or after the split date with the old share count is
not detected, and migrated legacy prices carry no split records.

## Generate a manual research list

For hand-trading support, generate a wider research list without widening the
actual trade gate:

```bash
quant decision research-list --date 2026-08-07 --no-news-risk --max-symbols 20
```

The command first builds the usual premarket calibration context, then writes:

```text
data/reports/daily/<date>/<run_id>/research.json
data/reports/daily/<date>/<run_id>/research_candidates.csv
data/reports/daily/<date>/<run_id>/research.md
data/reports/daily/<date>/<run_id>/news_research_prompt.md
```

Research buckets are intentionally broader than trade actions:

- `ACTIONABLE_CANDIDATE`: passed the existing action/review path.
- `RESEARCH_WATCHLIST`: technically interesting enough to research, but still
  requires manual judgment.
- `BLOCKED_BUT_INTERESTING`: has a setup worth reading about, but was blocked by
  defensive context, sector confirmation, or quality gates.
- `DEFENSIVE_RESEARCH`: defensive overlay context worth checking.

Copy `news_research_prompt.md` into a browsing-capable Codex session to summarize
recent news for the listed symbols. The prompt requires source links and dates
and asks for `重点研究` / `继续观察` / `暂时跳过`, not buy/sell instructions.

## One-command daily workbench

Run the full local decision stack with one command:

```bash
python scripts/run_daily_workbench.py --date 2026-08-07 --no-news-risk
```

Or call the canonical CLI directly:

```bash
quant decision daily-workbench --date 2026-08-07 --no-news-risk
```

`data/reports/daily/latest.md` and `<date>.md` are the short digest (can I buy, positions,
data, rankings, candidates); the full evidence stays in `<date>/<run_id>/digest.md`.

The runner uses one shared `run_id` and writes all core reports into one
directory:

```text
data/reports/daily/<date>/<run_id>/
```

The index files are:

```text
daily_index.json
daily_index.md
```

The daily index links the premarket plan, research list, 2x overlay radar,
optional position check, top research rows, leverage attention rows, and the
recommended next manual steps. It is an index only; it does not authorize trades.

To include the local news-risk veto layer, first fetch bounded news for the
symbols you care about:

```bash
quant data update-news --symbols NVDA,AMD,ASML,NET --start 2026-08-01T00:00:00Z
```

Then run without `--no-news-risk`:

```bash
python scripts/run_daily_workbench.py --date 2026-08-07
```

News is provider-rate-limited and budgeted by `configs/sources/news.yaml`. If no
news has been fetched, the dashboard's `新闻 (News)` tab will show an empty local-news
state rather than inventing summaries.

## Occasional 2x leveraged ETF overlay strategy

If you occasionally consider 2x long ETFs, use the separate subsidiary strategy:

```bash
quant decision leverage-overlay \
  --date 2026-08-07 \
  --underlying MU \
  --leveraged-etf MUU \
  --sector-etf SOXX \
  --catalyst-review-needed
```

To scan the configured 2x overlay radar across common watchlist-backed products:

```bash
quant decision leverage-overlay \
  --date 2026-08-07 \
  --all \
  --catalyst-review-needed
```

The command writes:

```text
data/reports/daily/<date>/<run_id>/leverage_overlay.json
data/reports/daily/<date>/<run_id>/leverage_overlay.md
data/reports/daily/<date>/<run_id>/leverage_overlay_prompt.md
```

Batch mode writes:

```text
data/reports/daily/<date>/<run_id>/leverage_overlay_universe.json
data/reports/daily/<date>/<run_id>/leverage_overlay_universe.md
data/reports/daily/<date>/<run_id>/leverage_overlay_universe_prompt.md
data/reports/daily/<date>/<run_id>/leverage_overlay_universe_candidates.csv
```

Some batch rows may show `generic_2x_watch` instead of a concrete 2x ETF ticker.
Those rows mean the underlying stock/index has a potentially attractive
risk-on setup for manual leverage research. They do not assert that a specific
leveraged product exists or is liquid enough to trade.

Batch reports also include `attention_status`:

- `FORMAL_2X_REVIEW`: the row reached the normal 2x review gate.
- `GENERIC_2X_RISKON_WATCH`: no product ticker is specified, but the underlying
  risk-on score is high enough to research a 2x expression manually.
- `UNDERLYING_RISKON_WATCH`: a concrete product row did not pass the full gate,
  but the underlying still deserves attention.
- `NO_LEVERAGE_ATTENTION`: no leverage-specific follow-up.

Actions are deliberately manual:

- `ALLOW_MANUAL_REVIEW`: all checklist items, including catalyst, passed.
- `NEED_CATALYST_REVIEW`: technical and risk gates passed, but catalyst/news
  still needs manual validation.
- `COMMON_STOCK_PREFERRED`: setup is interesting, but not strong enough for 2x.
- `NO_2X_TRADE`: one or more critical leverage gates failed.

This overlay is intentionally outside the main Buy-the-Dip strategy gate. It
does not add rows to `premarket.candidates`, does not create paper fills, and
does not override sector confirmation or manual review discipline. The full
framework and batch universe live in:

```text
docs/2x-leveraged-etf-framework.md
configs/universe/leverage_overlay_universe.yaml
```

## Refresh and open gates

Run a pre-open refresh from the latest premarket report:

```bash
quant decision preopen-refresh
```

Run T+30 or T+60 gate checks:

```bash
quant decision open-gate --minutes 30
quant decision open-gate --minutes 60
```

If you provide a broker snapshot CSV/JSON with `symbol,last_price,news_risk`,
the gate can return `KEEP`, `DEFER`, or `CANCEL`. Without a snapshot it returns
conservative `DEFER` rows rather than pretending intraday data exists.

## Missed stops

The position check also reviews the sessions before `--date`, starting from the
last time the current holding was journaled. If the holding's own stop was hit,
it returns `EXIT_STOP` (`missed_stop:<date>`, priced at today's close) every day
until you record a new fill. Holdings without `--stop-price` are not backfilled,
and missed targets are not reported. `unchecked_sessions` lists sessions with no
usable bar. Adjusted prices drift down with dividends, so verify the dated bar.
A partial sale counts as handling earlier misses; a stop hit after a fill but
before you journaled it is not reported.

Paper advance backfills too and dates the exit on the day it triggered. Only one
open paper position per symbol is allowed. A paper position hit
by a split stays open and blocks new paper buys of that symbol, because there is
no command to close it yet.

## Journal backups

Each daily run and `journal add-fill` copies `fills_manual`, `paper_fills`,
`manual_decisions` and `signal_log` to `<data dir>/backups/journal-<UTC date>.sqlite`. A same-day
backup is never overwritten by one with fewer rows. Backups sit on the same disk
as the source, so they do not survive disk failure. Stop scheduled jobs before
restoring.

- The database opens: copy `db/operations.sqlite` aside, then in
  `sqlite3 db/operations.sqlite` run `ATTACH '<backup file>' AS b;`. Then for
  each table listed by `SELECT name FROM b.sqlite_master WHERE type='table';`, get
  the backup's column names with
  `SELECT group_concat(name, ', ') FROM pragma_table_info('<table>', 'b');` and run
  `INSERT OR IGNORE INTO main.<table> (<columns>) SELECT <columns> FROM b.<table>;`.
  Never use `SELECT *`: an older backup can have fewer or differently ordered columns.
- The database is gone or will not open: move `operations.sqlite` and any
  `operations.sqlite-journal` aside first, then copy the backup to
  `db/operations.sqlite`. The backup holds no run history.

## Forward paper trading

Create paper entries from the latest premarket report:

```bash
quant paper update
```

Advance open paper positions and record paper exits when stop/target/time rules
trigger:

```bash
quant paper advance --date 2026-07-24
quant paper positions
quant paper fills
```

Paper fills are stored separately from manual fills in `paper_fills`.

## Run the local dashboard

```bash
streamlit run apps/decision_dashboard.py
```

The dashboard reads `daily_index.json`, daily reports, and
`data/db/operations.sqlite`. It is local and human-in-the-loop only. The main
tabs are:

- `今日结论` (first tab): whether the data can be trusted, which positions need
  attention, and existing reminders. Read-only; it creates no signal and shows
  unknown as unknown.
- `候选概览 (Candidates overview)`: daily index summary and next steps.
- `候选股 (Candidates)`: premarket and calibration candidates.
- `研究名单 (Research)`: manual research list and buckets.
- `新闻 (News)`: local point-in-time news articles and SEC/company events for report
  symbols.
- `2x 杠杆 (2x Overlay)`: concrete 2x products plus generic risk-on leverage watch rows.
- `持仓 (Portfolio)`: manual position checks.
- `报告 (Reports)`: Markdown artifacts.
- `数据检查 (Data Health)`: report metadata and quality artifacts.
