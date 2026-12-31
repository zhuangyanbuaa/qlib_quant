# 每日简报预测的到期核对

状态：已完成（2026-12-30）；新的 `/daily-brief` 流程未端到端跑过。只统计，不占步骤，不产生买卖信号，任何规则都不读取它。

## 目标

`/daily-brief` 每次写 3 条预测到 `data/reports/briefs/predictions.jsonl`，但没有代码核对对错。
加一个脚本，用本地价格判定到期的预测，打印每条结果和命中数。

## 现状和约束

- `claim` 是自由文本，程序不能可靠解析。所以以后的预测要多带一个结构化字段 `check`。
- 已有 6 条（session 2026-11-20 和 2026-12-29 各 3 条）没有 `check`。不改写日志，在脚本里人工转写一份，可在 git 里审查。
- 库里的 `close` 是复权价，事后会变。实例：MUU 2026-11-20 当时是 9.64，2026-12-27 重抓后是 9.286628；
  预测阈值 9.28 用的是旧口径。直接比较会把“未命中”判成“命中”（2026-11-25 新口径 9.0843，换算回旧口径约 9.43）。
- `src/quant_system/cli.py`、`apps/`、`configs/` 正被另一项工作修改，本计划不碰。

## `check` 格式

    {"start": "2026-12-30", "end": "2027-01-06", "mode": "all", "conditions": [["<", 688.98]]}
    {"end": "2027-01-08", "mode": "relative", "versus": "QQQ", "op": "<"}

- `mode: all`：`start` 到 `end` 的每个交易日收盘都满足所有条件。`any`：至少一个交易日满足所有条件。
  单日预测写 `start == end`，用 `all`。
- `relative`：从 `session` 收盘到 `end` 收盘，`symbol` 的涨跌幅与 `versus` 相比满足 `op`。
- `op` 只允许 `<` `<=` `>` `>=`。阈值是有限正数（不接受 bool）。不允许多余或缺少的键。
- 日期必须是字符串且等于 `date.fromisoformat(s).isoformat()`，转成日期后再比较；类型错误也报 `ValueError`。
- `start`、`end` 是纽约交易所交易日，`start > session`，`end >= start`；relative 要求 `end > session`，`versus != symbol`。

## 步骤

1. `assemble.py`：加 `validate_check(check, *, session, symbol)`，不合法时 `raise ValueError(原因)`。
   `validate_preds` 对每条预测要求 `check` 并调用它，不合法就 `fail`，仍然什么都不写；写日志时带上 `check`。
   交易日用 `quant_system.domain.clocks.NyseSessionClock().calendar` 判断。
2. 新建 `.claude/skills/daily-brief/score.py`，从同目录的 `assemble` 引用 `validate_check` 和 `BRIEFS`：
   - `LEGACY_CHECKS`：键为 `(session, 在该 session 内的序号)`，值为 `(symbol, check)`，内容见下表；日志里的 symbol 对不上就 `无法核对`。
   - 价格用 `DuckDBAnalytics.query_price_versions`，数据库放临时目录（同 `apps/decision_dashboard.py:865` 的做法），
     价格根目录用 `ParquetRepository(...).daily_prices_root`。先用 `price_quality_mask` 去掉坏数据，再对每个交易日取 `fetched_at_utc` 最新的一条。
   - 换算口径：`then` = 基准日（`session`）在 `fetched_at_utc <= data_cutoff_utc` 时的最新收盘；`now` = 基准日现在的最新收盘；
     窗口内的收盘乘以 `then / now` 后再和阈值比较。relative 是两个日期的比值，不用 `then`。
   - 判定顺序：没有 `check` 或 `check` 不合法 → `无法核对`；`end` 晚于 `latest_completed_session(now)` → `未到期`；
     基准日到 `end` 之间缺任何一个交易日的价格，或缺 `then` → `无法核对`；
     相邻两日收盘比值达到 `PRICE_BREAK_RATIO`（`quant_system.decision.watchlist`）→ `无法核对`；
     口径不一致 → `无法核对`。判断方法：在基准日到 `end` 的最新记录里找“触发记录”：带 `provider_revision` 标记，或
     （仅基准日之后）`split_factor != 1`、`dividend / close > 0.005`；`now` 与 `then` 不同时基准日也算。
     有触发记录时，取它们最晚的 `fetched_at_utc`，要求基准日到 `end` 的每条记录抓取时间都不早于它；
     `created_at` 不早于窗口首日开盘（`all`/`any` 用 `start`，`relative` 用 `session` 的下一个交易日）→ `无法核对`（写预测时结果可能已知）；
     否则 `命中` 或 `未命中`。
   - 以上每一项检查，relative 都对 `symbol` 和 `versus` 各做一遍。时间一律按带时区的时刻比较（DuckDB 返回本机时区）。
   - 缺价格时，说明里写出代码和补数据的命令 `uv run quant data update-prices --symbols X`。
   - 输出：每条一行（session、symbol、claim、结果、说明）。说明里写出决定结果的数：窗口最低和最高收盘（已换算），或两者涨跌幅。
     最后一行：`到期 N 条，命中 H，未命中 M，无法核对 U；未到期 P 条`。到期判定数（H+M）少于 30 时加一句“样本不足，不能说明预测准不准”。
   - 日志不存在或为空：打印“没有预测”，退出码 0。日志某行损坏：报行号，退出码 2。不写任何文件。
3. `SKILL.md`：步骤 4 说明 `check` 字段和两个例子，要求 `claim` 的文字和 `check` 意思一致、阈值取自底稿；
   `assemble.py` 因 `preds.json` 不合法而报错时，允许按错误信息重写 `preds.json` 并重跑一次（其他部分仍在 `.tmp`），再失败才停止；
   新增步骤 5 运行 `uv run python .claude/skills/daily-brief/score.py`，失败只报告，不影响已写好的简报；结尾回报加上汇总行。
4. `docs/daily-runbook.zh.md` 的“每日持仓简报”一节加一句命令说明。该文件有别人未提交的改动，只加这一句。
5. 测试：更新 `tests/unit/test_daily_brief_assemble.py`（`PREDS` 带 `check`，日志含 `check`，非法 `check` 不写任何文件）；
   新建 `tests/unit/test_daily_brief_score.py`，用小的内存价格表覆盖：all / any / 双条件 / relative 的命中和未命中、
   MUU 式事后复权（不换算会判错）、重抓后口径不一致、窗口内大额分红（基准日未重抓）、拆股、`versus` 缺价格、结果已知后才写的预测、
   `+09:00` 的抓取时间、非规范日期和非字符串日期、旧预测 symbol 对不上、缺交易日、价格断层、未到期、没有 `check`、日志损坏、6 条旧预测的转写全部通过 `validate_check`。

## 旧预测的转写

| session | 序号 | symbol | check |
|---|---|---|---|
| 2026-11-20 | 0 | MU | 2026-11-23 至 2026-12-04，all，`<= 786.65` |
| 2026-11-20 | 1 | QQQ | 2026-11-27 当日，all，`< 710.88` |
| 2026-11-20 | 2 | MUU | 2026-11-23 至 2026-12-04，any，`< 9.28` |
| 2026-12-29 | 0 | QQQ | 2026-12-30 至 2027-01-06，all，`< 688.98` |
| 2026-12-29 | 1 | SOXX | 2026-12-30 至 2027-01-06，all，`>= 128.34` 且 `<= 149.05` |
| 2026-12-29 | 2 | SOXX | 至 2027-01-08，relative，`<` QQQ |

## 已知局限

卖出后不再更新的代码，其预测会停在 `无法核对`，按提示补数据即可；不改 `symbols.py`。

每天只追加新交易日，旧交易日不一定重抓，所以指数 ETF 的小额分红（约 0.2%）可能留在价格里看不出来。
结果贴着阈值时要看说明里的数字，在代码里用 `shortcut:` 注明。

## 审查记录

第 1 轮（Sonnet，8 条）：7 条采纳；第 5 条（把未到期预测的代码并入每日更新）改为记录局限。

代码审查（Sonnet，6 条）：全部处理。必修的一条：价格是 32 位浮点，贴着阈值会判反，比较前先四舍五入到 3 位小数。

## 验收

- 上述测试、`ruff check`、`ruff format --check` 通过，全量测试没有新增失败。
- 对真实日志运行：3 条到期，MU 和 QQQ 命中，MUU 未命中，其余 3 条未到期。
