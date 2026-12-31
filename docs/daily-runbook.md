# Daily Runbook

This runbook is the daily manual workflow for the local decision-support system.
It is intentionally human-in-the-loop: the repo generates reports, research
lists, risk context, and prompts; it does not place broker orders.

Use NYSE session dates in `YYYY-MM-DD` form. If `--date` is omitted, most daily
commands use the latest completed NYSE session from the exchange calendar.

If the `quant` command is not available in your shell, use `uv run quant ...` or
run the one-command wrapper:

```bash
python scripts/run_daily_workbench.py
```

## Daily sequence

### 1. Refresh price data

Run this after the latest US session has completed and Yahoo data should be
available:

```bash
uv run quant data update-prices --all-stored
```

What it does:

- updates every symbol already present in DuckDB;
- respects provider rate limits, retry/backoff, and daily call budgets;
- appends new raw Parquet records instead of mutating old successful records;
- refreshes DuckDB analytical views;
- writes a quality report under `data/reports/quality/`.

If you only want to refresh one configured universe:

```bash
uv run quant data update-prices --universe configs/universe/ai_watchlist.yaml
uv run quant data update-prices --universe configs/universe/ai_satellite_watchlist.yaml
uv run quant data update-prices --universe configs/universe/hedge_overlay.yaml
```

Use `--all-stored` for the normal daily routine after initial backfill.

### 2. Optional: refresh local news

News is not fetched automatically by the dashboard or the one-command daily
runner. If you want the news-risk layer to use fresh provider data, fetch a
bounded symbol set first:

```bash
uv run quant data update-news \
  --symbols NVDA,AMD,AVGO,ASML,TSM,MU,ARM,MRVL,ANET,VRT \
  --start 2026-08-03T00:00:00Z
```

What it does:

- fetches provider news and SEC/company events when configured;
- applies rate limits and daily budgets from `configs/sources/news.yaml`;
- writes point-in-time raw news/event Parquet;
- classifies events with deterministic rules or optional FinBERT;
- marks timeout/model failures as `DEGRADED` instead of silently trusting stale
  inference.

For normal usage, keep this list small: focus on existing positions, top
premarket candidates, and names you are likely to manually research. If you do
not fetch news, run the daily workbench with `--no-news-risk`.

### 3. Generate the daily workbench

Conservative default when news is not refreshed:

```bash
python scripts/run_daily_workbench.py --no-news-risk
```

With local news-risk enabled after step 2:

```bash
python scripts/run_daily_workbench.py --news-risk
```

For a specific NYSE session:

```bash
python scripts/run_daily_workbench.py --date 2026-08-07 --no-news-risk
```

What it does:

- generates the premarket Buy-the-Dip plan;
- attaches market/sector/stock rotation context;
- attaches read-only LightGBM rank context when available;
- generates a broader manual research list;
- writes a Codex news-research prompt for the selected symbols;
- scans the separate 2x leveraged overlay radar;
- checks manual positions if recorded;
- writes `daily_index.json` and `daily_index.md`.

Primary output:

```text
data/reports/daily/<date>/<run_id>/daily_index.md
data/reports/daily/<date>/<run_id>/daily_index.json
```

Open `daily_index.md` first. It is the table of contents for the day.

### 4. Review the generated research prompt

Open:

```text
data/reports/daily/<date>/<run_id>/news_research_prompt.md
```

Copy it into a browsing-capable Codex session and ask for recent-news
summaries. The prompt is deliberately not a buy/sell instruction; it asks for
source-linked context and a manual classification such as:

- `重点研究`
- `继续观察`
- `暂时跳过`

Use this step for names in the research list, satellite watchlist, and any
2x/generic leverage attention rows.

### 5. Optional: open the local dashboard

```bash
streamlit run apps/decision_dashboard.py
```

What it shows:

- `今日结论` (first tab): data blocks, positions needing attention, and existing reminders (read-only, no new signals), plus closing market indicators from local daily bars, a rebound watch card after a large drop and that day's brief news (display only);
- `候选概览 (Candidates overview)`: `daily_index` summary and next manual steps;
- `候选股 (Candidates)`: premarket and calibration candidates;
- `研究名单 (Research)`: wider manual research list;
- `新闻 (News)`: local point-in-time news already stored in Parquet;
- `2x 杠杆 (2x Overlay)`: concrete 2x products plus generic risk-on leverage watch rows;
- `持仓 (Portfolio)`: manual position checks;
- `报告 (Reports)`: generated Markdown artifacts;
- `财经日历 (Calendar)`: macro releases, FOMC, earnings and other events plus Federal Register documents (display only);
- `宏观 (Macro)`: CPI, core PCE, payrolls, unemployment and the 10-year real yield (display only);
- `行业 (Industry)`: semiconductor-industry data (display only);
- `数据检查 (Data Health)`: information refresh status (信息刷新), report metadata and quality context.

Stop it with `Ctrl-C` in the terminal where Streamlit is running.

### 6. Optional: pre-open and open gates

Before market open:

```bash
uv run quant decision preopen-refresh
```

T+30 and T+60 checks:

```bash
uv run quant decision open-gate --minutes 30
uv run quant decision open-gate --minutes 60
```

Without a broker/intraday snapshot, these gates are conservative and may return
`DEFER`. That is intentional: the system must not pretend daily bars contain
point-in-time intraday information.

### 7. Optional: update manual journal and paper ledger

Record an actual manual fill:

```bash
uv run quant journal add-fill \
  --symbol NVDA \
  --side BUY \
  --quantity 10 \
  --price 120.50 \
  --stop-price 112.00 \
  --target-price 138.00 \
  --fill-time 2026-08-07T13:30:00+00:00
```

Check reconstructed manual positions:

```bash
uv run quant journal positions
```

Check whether existing manual positions should be held, reduced, or exited:

```bash
uv run quant decision positions --date 2026-08-07
```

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

### Missed stops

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

### Journal backups

Each daily run and `journal add-fill` copies `fills_manual`, `paper_fills`,
`manual_decisions`, `signal_log` and `tier_forward` to `<data dir>/backups/journal-<UTC date>.sqlite`. A same-day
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

Forward paper trading:

```bash
uv run quant paper update
uv run quant paper advance --date 2026-08-07
uv run quant paper positions
```

Manual fills and paper fills are separate SQLite tables. Paper results are for
workflow calibration only.

## Scheduled information refresh, calendar and industry data

This data is display only: no strategy, rule, gate or backtest reads these information tables
and boards. The one exception is the daily prices filled in by the `board_prices` step, which go
into the ordinary daily price layer, the same as `data update-prices`.

### Update an existing machine

```bash
git switch dev
git pull --ff-only
uv sync
```

`uv sync` installs the new `openpyxl` dependency. The launchd job definition is unchanged, so
the automation does not need reinstalling; the next tick reads the new
`configs/operations/daily.yaml`.

### The scheduled `info` job

- When: from 150 minutes after the actual close (`info_after_close_minutes`; usually 07:30 Tokyo
  the next day during US daylight saving time) until 90 minutes before the next session opens. Like the other
  scheduled jobs, it does not run unless Telegram is configured.
- Two phases, each a child process: `fetch` (at most 50 minutes, leaving 10 for the boards),
  then `boards` (at most 10 minutes). The boards phase still runs after a failed or timed-out
  fetch.
- Fetched: SqueezeMetrics GEX / DIX (first; on early-close days the same-day value arrives with
  the next run), earnings calendar, option snapshot (holdings and semiconductor leaders; option
  history cannot be backfilled), board prices, FRED release dates, Federal Register, CFTC COT,
  FRED observations (last session of the week only) and the four automatic industry sources.
  Boards: sentiment, options, calendar, macro, industry.
- Retries: at most 2 attempts, 15 minutes apart. Fetch steps already SUCCESS / SKIPPED are not
  fetched again; boards are always rebuilt.
- It sends no Telegram messages. Within a tick, `info` waits while the daily report can still
  retry (without spending an attempt), and messages already queued are sent before it starts.

### Run by hand and check status

```bash
uv run quant automation info-refresh
uv run quant automation info-refresh --phase fetch
uv run quant automation info-refresh --phase boards
uv run quant automation status
```

Without `--phase` both phases run. Only the latest completed session can be refreshed
(`--session YYYY-MM-DD` names it; any other date is rejected). The exit code is 1 unless the
result is `SUCCESS`. `info_refresh` in the `status` output gives the latest refresh's `session`,
`status` and `failed_steps`; the dashboard's 信息刷新 block under 数据检查 (Data Health) shows the
same (that tab appears only when a daily report exists).

| Status | Meaning | What to do |
| --- | --- | --- |
| `FAILED` | Some steps did not finish (including `NOT_STARTED` at the deadline) | The scheduled job retries while it has attempts left; a manual rerun fetches only unfinished steps |
| `DEGRADED` | Steps still unfinished after the last scheduled attempt; no more automatic retries | Check `failed_steps` and rerun by hand before the next session closes |
| `SKIPPED` (single step) | Missing setting, no symbols, or not the last session of the week (FRED observations); not a failure | Usually nothing; add the setting if you want the data |
| `SKIPPED_BUSY` | Another refresh (or, in `tick` output, another scheduler process) is running | Wait for it to finish, then run again |

A `SKIPPED` step is not fetched again for the same session: a newly added setting takes effect
from the next session's refresh.

### Optional settings

Set them in the local `.env`, never committed:

| Setting | When missing |
| --- | --- |
| `QUANT_FRED_API_KEY` | Both FRED steps (release dates, observations) are `SKIPPED` |
| `QUANT_ALPHA_VANTAGE_API_KEY` | Earnings calendar is `SKIPPED` |
| `QUANT_SEC_USER_AGENT` (app name plus a real contact email) | SEC industry data (capex, RPO) is `SKIPPED` |

### Calendar and industry tabs

Open the dashboard with `streamlit run apps/decision_dashboard.py`:

- 财经日历 (Calendar): pick a data session and a window (3 sessions / 1 week / 1 month); shows
  each event's local date and time, Tokyo time, missing sources and recent Federal Register
  documents.
- 行业 (Industry): tables grouped into demand, supply, data centers and power, with a line
  chart for series that have at least 3 points.

### Macro tab

宏观 (Macro) shows CPI (year and month on month), core PCE (year and month on month), payrolls
change, the unemployment rate and the 10-year real yield: latest value, previous value, change,
release date and line charts. Display only: no rule reads it. The board is rebuilt daily, but
FRED values are fetched only on the last session of the week. Update by hand with:

```bash
uv run quant data fred-backfill
uv run quant data macro-board
```

`macro-board --as-of <ISO UTC>` rebuilds what was visible at that time. When a month is not
published, the month-on-month and year-on-year values that depend on it are empty.

### Industry data

Four automatic sources: TWSE (TSMC monthly revenue), US Census (data center construction
spending), Epoch AI (data center power and site count; CC-BY, credit Epoch AI) and SEC XBRL
(quarterly capex for Microsoft, Google, Amazon, Meta and Oracle; RPO for Microsoft, Google and
Oracle). Amazon's capex is broader: it includes software and other intangibles. DRAM spot
prices and the H100 rental index are external links on the Industry tab only; no values are
stored.

The other series (capex guidance, GE Vernova, Taiwan export orders, Korea first-20-days chip
exports, worldwide semiconductor sales) are entered by an agent. Run `/industry-update` in
Claude Code (see `.claude/skills/industry-update/SKILL.md`), or run by hand:

```bash
uv run quant industry due
uv run quant data import-industry --file <file.json>
uv run quant industry board
```

`due` lists series never entered or stale, with their allowed source hosts. `import-industry`
validates the whole file: exit code 1 (`INVALID`) and 2 (`NEEDS_REVIEW`, with `needs_review`
entries) write nothing. Use `--confirm <series_id>:<period_end>` (repeatable) only for entries
the user has explicitly accepted, one by one. Run `industry board` afterwards to rebuild the
board.

## Weekly review

Once per week, run or inspect the latest calibration artifacts:

```bash
python scripts/strategy_calibration_closure.py
```

Review:

- whether `RELAXED` candidates helped or added noise;
- whether defensive overlay warnings arrived early enough;
- whether `generic_2x_watch` rows were useful or too noisy;
- whether the news prompt changed any manual decision;
- whether any data-quality or stale-source issue blocked recommendations.

Do not promote looser rules from a single good week. Prefer robust behavior
across drawdowns, reversals, and flat markets.

## Troubleshooting

### `ModuleNotFoundError: No module named 'quant_system'`

Use one of these:

```bash
uv run quant --help
python scripts/run_daily_workbench.py --no-news-risk
PYTHONPATH=src .venv/bin/python -m quant_system --help
```

### Empty dashboard 新闻 (News) tab

This means no local news/events were found for the report symbols and cutoff.
Run `quant data update-news --symbols ...` first, then rerun the workbench with
`--news-risk`.

### Price update is blocked

Read the quality report path printed by `update-prices`. A missing or stale
critical price source must block recommendations; do not override it by hand
unless you first fix the source data and rerun the report.

### Which report should I open first?

Open:

```text
data/reports/daily/<date>/<run_id>/daily_index.md
```

It links the day’s premarket plan, research list, leverage overlay, position
check, and recommended next manual steps.
