# Track B5 — Options snapshots (sub-plan of 2026-12-12-conservative-rotation.md)

Status: v2 (2026-12-20), cross-review rounds 1-2 absorbed (12/12 accepted, see Review log). Display and forward snapshots only: options
cannot be backtested or used in rules (no free history). No Track A module reads any of it
(AST ban on `quant_system.board` / `events` already exists; the string scan is extended). B2, B4
out of scope. CBOE daily put / call statistics: no stable free source verified → not built.

目标：每日为持仓与半导体龙头存期权近平值报价快照，计算平值 IV、财报隐含波动幅度（首个财报后到期日的 ATM 跨式）、
自有历史足够后的 IV rank，显示在看板与事件日历；`^VVIX`、`^SKEW` 加入价格与情绪看板。
完成标准：`.venv/bin/python -m pytest -q` 除已知 libomp 环境失败外全部通过；`ruff check .` 无告警；
冒烟 `tests/integration/test_options_smoke.py`（假 ticker fixture → adapter → raw Parquet → view → 指标 →
`quant options board` → options.json）通过；测试不发外部请求。

## Facts (checked 2026-12-20)

- yfinance 1.5.1 (`pyproject.toml:23` `>=1.2,<2`); only used in `src/quant_system/ingestion/yahoo.py`
  (injectable `download` function; `source_version = f"yfinance-{version('yfinance')}/adapter-5"`).
- `Ticker.options` → tuple of `'YYYY-MM-DD'`; `option_chain(expiry)` → calls / puts with
  contractSymbol, lastTradeDate (UTC), strike, lastPrice, bid, ask, change, percentChange, volume,
  openInterest, impliedVolatility, inTheMoney, contractSize, currency; `.underlying` has
  `regularMarketTime` (epoch), `regularMarketPrice`, `marketState`. No chain-level quote time.
  On a weekend the previous session's bid / ask are returned. Deep ITM IV can read 5-7 (500-700%)
  and openInterest 0.
- `^VVIX`, `^SKEW` daily bars available via `yf.download` (volume 0). Not in `prices.yaml`;
  critical price symbols are SPY, QQQ, benchmark (`quality/prices.py:13`), snapshot-required adds
  `^VIX` only — adding them touches no gate.
- Symbols: `_earnings_calendar_symbols` (`cli.py:1250-1261`, holdings + digest universe) and
  `load_rotation_leaders_config().symbols_for("semiconductors")` (`universe/config.py`).
- Next earnings date for display: `query_earnings_calendar_upcoming` (latest AV snapshot ≤ cutoff).

## Design decisions

- D-O1 Add `^VVIX`, `^SKEW` to the `proxies` in `configs/reports/daily_digest.yaml` (backfill on the data
  device) and to
  the B3 sentiment board indicators (`vvix`, `skew`: value + 5-year percentile, same rules).
- D-O2 Adapter `ingestion/options.py`, injectable `ticker_factory` (tests use a fake Ticker built
  from fixtures). Symbols = holdings ∪ semiconductor leaders as of the run date, capped by config
  `max_symbols: 25` (holdings first). Per symbol at most 3 calls: `options`, the expiry nearest to
  30 calendar days (≥ 7 days), and the first expiry strictly after the next earnings date when
  that date is within 60 days (skipped when unknown). Budget `calls_per_minute: 30`,
  `daily_call_budget: 300` via `build_guard`. yfinance itself may issue consent / cookie / crumb
  requests and a bounded internal retry per call (`yfinance/data.py`), up to ~6 HTTP requests.
  Preferred: pass a counting session to `yf.Ticker(..., session=...)` and charge the budget with
  the actual HTTP request count after each call; before each call at least 6 units must remain.
  If a counting session is not feasible with yfinance 1.5.1, every call is charged a fixed
  `request_cost: 6`. The implementer reports which. A failure for one symbol is recorded and the
  run continues; no retries beyond the guard. Test: budget stops the run cleanly when < 6 remain. `source="yahoo_options"`,
  `source_version = f"yfinance-{version('yfinance')}/options-1"`.
- D-O3 Raw table `option_quotes` (append-only): per stored contract symbol, underlying, expiry,
  right (C / P), strike, bid, ask, last_price, last_trade_utc, volume, open_interest,
  implied_volatility, underlying_price, underlying_time_utc (= `regularMarketTime`),
  quote_session, purpose (`atm_30d` / `post_earnings`), earnings_date (nullable) +
  INGESTION_FIELDS; `available_at_utc = fetched_at_utc`. Only strikes within ±10% of the
  underlying price are stored. A contract that serves both purposes is stored once per purpose.
- D-O3a Quote session: yfinance has no option quote time, so `quote_session` = the latest XNYS
  session whose close is ≤ fetch time. A fetch between a session's open and close is stored with
  flag `intraday` and `quote_session = null`; such rows are excluded from metrics, the board and
  the IV history (test: Friday close IV 0.20, Monday 20:00Z fetch IV 0.40 → Friday stays 0.20).
  Every row carries `quote_time_unverified`. A chain is flagged `stale_quote` when the NY date of
  the underlying `regularMarketTime` is not the quote_session date, or when none of the ATM
  contracts traded (lastTradeDate NY date) on that session (test: underlying 20:59:59Z with ATM
  trades that day, fetch 21:05Z → not stale). Test: yesterday's bid / ask unchanged with a
  fresh underlying time and no trade today → `stale_quote`.
- D-O3b No cross-run mixing: table `option_fetch_runs` (symbol, quote_session, row_count,
  status ok / empty / failed + INGESTION_FIELDS) records every attempt, including empty chains.
  The reader selects, per (symbol, quote_session), the latest **run marker** with fetched_at ≤
  cutoff and returns only that run's rows; an empty or failed latest run → `missing` (test: run 1
  full ATM pair, later run 2 empty → missing); metrics are never
  computed from contracts of different runs. Test: run 1 has only a usable call at strike 100,
  run 2 only a usable put at strike 100 with another underlying price → `no_usable_atm`.
- D-O4 Metrics, pure functions `board/options.py` over raw rows of one (symbol, quote_session,
  expiry): a quote is usable when bid > 0, ask ≥ bid, (ask − bid) / mid ≤ 0.5, and
  0.01 ≤ IV ≤ 3.0. ATM strike = the listed strike nearest to the underlying, and it must lie within
  2.5% of the underlying; if that strike lacks a usable call and put, or no strike is within
  2.5%, the result is `no_usable_atm` (no fallback to other strikes). Test: underlying 100,
  strike 100 unusable, strike 110 usable → `no_usable_atm`.
  `atm_iv` = mean of call / put IV; `straddle_mid` = call mid + put mid; `implied_move_pct` =
  straddle_mid / underlying_price (for `post_earnings` only). No usable ATM pair → metrics `None`
  with flag `no_usable_atm`. Over the symbol's own 30-day `atm_iv` snapshots in the last
  252 sessions (only when ≥ 200 exist, flag `insufficient_history` otherwise): `iv_rank` =
  (current − min) / (max − min) × 100 (`None` with flag `flat_history` when max = min) and
  `iv_percentile` = percent rank; both shown, labelled; JSON never contains NaN / inf.
  Test: `[0.20]×198 + [1.00, 0.30]` → iv_rank 12.5, iv_percentile ≈ 99.5.
- D-O5 `quant options snapshot` (fetch + store) and `quant options board [--as-of]` →
  `data/reports/options/<session>/options.json` (cutoff default = run time, session helper shared
  with events / sentiment). Each row: symbol, quote_session, quote_time_utc, atm_iv, iv_rank,
  earnings_date, post-earnings expiry, implied_move_pct, flags, source_version, fetched_at_utc.
  Missing snapshots shown as `missing`, never filled.
- D-O6 Dashboard tab "Options" (same pattern as Sentiment: own session picker, pure
  `options_to_rows`, renders without daily reports). `events calendar` earnings rows gain
  `implied_move_pct` / `atm_iv` from the latest options snapshot ≤ cutoff whose `earnings_date`
  equals the row's report date and whose expiry is after it (nullable, with its quote_session);
  test: an earnings date moved from 2027-01-20 to 2027-02-03 → null, not the old straddle, so the calendar and a later B2 brief can splice it.
- D-O7 Isolation: string scan gains `option_quotes`, the options reader name and `board.options`.

## Review log

Round 1 (gpt-6.1-sol, 7 findings, all accepted): purpose in the storage key (D-O3); yfinance
internal requests vs budget → request_cost 3 (D-O2); no option quote time → quote_session from
fetch time + staleness flags (D-O3a); no cross-run mixing (D-O3b); strict ATM, no fallback
(D-O4); iv_rank vs iv_percentile (D-O4); earnings_date match for calendar enrichment (D-O6).
Round 2 (gpt-6.1-sol, 5 findings, all accepted): yfinance consent flow up to ~6 requests →
counting session or cost 6 (D-O2); stale by NY date not close time (D-O3a); intraday rows
excluded (D-O3a); run markers for empty runs (D-O3b); flat history (D-O4).

## Steps

| # | 步骤 | 类别 | 执行者 | 产出 |
|---|------|------|--------|------|
| 1 | D-O1 配置 + D-O2/D-O3 adapter、raw 表/view/reader、CLI `options snapshot`、测试 | 实作 | implementer（Copilot 沙箱无法运行 .venv） | 代码 + 单测 |
| 2 | D-O4 指标纯函数 + D-O5 board + D-O6 看板 tab 与日历增强 + sentiment 加 vvix/skew + D-O7 + 冒烟 | 实作 | implementer | 代码 + 单测 + 冒烟 |
| 3 | preflight：全量 pytest、ruff、diff 范围、无网络 | 操作 | operator | 检查结果 |
| 4 | 检查点 B5：向用户报告 | 汇报 | 主 session | 报告 |

需要我手动：
- [ ] 去哪里：数据机
      做什么：`quant data update-prices --symbols '^VVIX,^SKEW' --backfill-start 2009-01-01`；每个交易日收盘后运行 `quant options snapshot`（可加入现有日常流程）
      带回来：首日 options.json 中 missing / no_usable_atm 的标的
      阻塞哪一步：不阻塞
