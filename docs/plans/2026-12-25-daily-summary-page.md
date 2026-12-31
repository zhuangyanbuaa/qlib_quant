# "今日结论"页（只显示信息）

用户 2026-12-25 决定：R1 和大盘开关都未通过，停止找买卖规则，改做这一页。
状态：v2，Sonnet 审查 20 条全部采纳，已完成（2026-12-25）。替代主计划 "Daily conclusion page" 一节的首版范围；那一节的动作、轮动、评论和 `daily_conclusion.json` 都不做。

## 目标

打开看板第一眼就知道三件事：数据能不能信、持仓有没有要处理的、现有系统给了哪些提醒。
**不产生新的买卖信号，不重新计算任何指标，只读已有文件和交易日志。**
总原则：**不知道就显示"未知"，绝不显示成"没事"。**

## 数据来源和选取

同类文件有多份时一律按 `metadata.generated_at_utc` 取最新，不按文件修改时间。

- 主日报：所选日期下最新的 `daily_index.json`。提醒和数据状态只取这一份。
- 阻断：同一日期下任何 `status` 为 `BLOCKED` 或 `FAILED` 的 `digest.json`（不看 `publication_kind`，盘中检查和研究导入也可能阻断）。
- 持仓检查：所选日期下最新的 `positions.json`，可以来自单独补跑的 run；显示其时间和 run_id。"需要处理"的数量从它的行里数（`recommended_action != HOLD`），不用主日报的计数。
  "已完成检查" = 有这份文件且能读；主日报 `components.positions.status = SKIPPED` 且没有补跑的，算未检查。
  SKIPPED 时只有生成时间晚于主日报的 `positions.json` 才算已检查。
- 交易日志：用 `sqlite3` 的 `mode=ro` 直接读 `fills_manual`，再交给 `reconstruct_open_positions`。
  **不用 `OperationsRegistry`**（它会建库、建表）。库或表不存在、打不开、重建报错 → "日志不可读"。
- 风险底稿：`session` 不晚于所选日期的 `portfolio_risk.json`，按 `(session, data_cutoff_utc)` 取最新。

损坏或读不了的 JSON：跳过并记下文件名；若因此没有主日报 → 按"日报损坏"处理。文件损坏只影响本页对应的块，本页不抛异常。
所选日期下有任何被跳过的坏文件 → 黄色 `有 N 个报告文件损坏，结论可能不完整`（与其他黄色并列，不可能是绿色）；坏的风险底稿只有日志有持仓时才计入。
会用到的字段类型不对（底稿 `session` 不是 ISO 日期、`status` 不是字符串、列表字段不是列表、持仓行 `symbol` / `recommended_action` 不是字符串）按坏文件处理。本页出现意外异常时只显示 `今日结论生成失败，状态未知：<异常类型>`，其他标签照常。
其他标签原有的 `_latest_json` 遇到坏文件会让整个看板打不开：改成跳过坏文件、返回下一份可读的，并提示跳过的文件名。
`_render_live_journal` 也用本页的只读日志读取（不建库），不可读时显示"交易日志不可读"。

## 页面（中文，第一个标签"今日结论"）

原 "Today" 标签改名 "Candidates overview"，内容不变。其余标签不动。

### 1. 一句话状态

红色（取第一条）：
1. 有阻断，且没有主日报或阻断晚于主日报 → `<所选日期> 数据阻断，没有结论` + 原因。
2. 没有可读的主日报 → `<所选日期> 没有主日报` 或 `日报损坏`。

红色时不显示第 3 块；第 2 块只显示日志里的持仓、成本和已录的止损价。

黄色（所有符合的都列出，不互相遮盖）：
- 所选日期早于最近已收盘交易日（`NyseSessionClock.latest_completed_session`）→ `旧报告（<日期>），最近收盘是 <日期>`。
- 有持仓需要处理 → `N 个持仓需要处理`。
- 有 HOLD 但待核对（`stop_touched_on_entry_day_unverified`，或 `unchecked_sessions` 非空）→ `N 个持仓待核对`。
- 没有完成持仓检查 → `持仓未检查`；日志不可读 → `交易日志不可读`。
- 有成交的 `created_at_utc` 晚于持仓检查时间，或两边代码 / 股数不一致 → `检查后日志有变化，请重跑 quant decision positions --date <所选日期>`。

都不符合才显示绿色：日志有持仓 → `没有需要处理的持仓`；日志没有持仓 → `日志里没有持仓`。

另外：所选日期晚于最近收盘日 → 黄色 `所选日期晚于最近收盘日（<日期>）`；主日报缺 `status`（或不是 COMPLETED / DEGRADED）→ 黄色 `主日报状态未知`；
有持仓行且持仓检查的 `market_regime` 不是 GREEN / YELLOW / RED → 黄色 `市场状态未知，防御轮换未检查`。
主日报 DEGRADED 不改颜色，绿色句后附 `；数据有缺，见下方“数据状态”`。
重跑命令只在所选日期等于最近收盘日时给出；旧日期只写 `检查后日志有变化，下表以当天的检查为主，与现在的日志不同`。

固定小字：`只汇总已有报告，不构成买卖建议。R1 移动出场规则和大盘开关检验未通过，未启用；现行止损、目标和到期检查照常。`

### 2. 持仓

- 表：代码、股数、成本、现价、浮动盈亏 %、止损、处理标签（中文 + 原代码）、原因、待核对提示。
  原因是 `missing_price_bar` 或 `split_since_recorded:*` 时，报告里的现价是用成本价填的：现价和盈亏显示"未知"；拆股行的止损标"拆股前数值"。
- 日志没有持仓 → `交易日志里没有持仓（最后一笔成交 <纽约日期>）。这不等于券商账户为空；如有持仓，请先补录成交。` 从无成交 → "日志为空"。持仓检查里有行时，提示之外仍列出这些行。
- 风险底稿（日志有持仓时才显示）：日期、状态、违规项、压力测试。`BLOCKED` 的显示阻断原因，不显示"无违规"。
  日期不等于所选日期，或 `data_cutoff_utc` 早于最后一笔成交录入时间 → 标"旧底稿，仅供参考"。
  所选日期就是最近收盘日时才给出命令 `quant portfolio risk`（它只能算最近收盘日）。
  `unconfigured_rules` 非空 → `未检查（未设置限额）：<规则名>`，不写"无违规项"；只有 `violations` 和 `unconfigured_rules` 两个键都存在且为空才写"无违规项"，缺键写"未知"。
  `assumed_1x` 非空 → `以下代码杠杆倍数未知，按 1 倍计算，损失可能被低估：…`。

### 3. 现有提醒（只放数量和标签名，标明不是买入许可）

- 规则通过的候选：总数和可执行数（`candidate_count`、`execution_eligible_candidate_count`）；研究名单数；2x 关注数。
- 恐慌再入场：今日触发 = `counts.with_trigger`；另列在跟踪的回合 `active_total`，照抄 `simulated_state_note`（中文写"模拟状态，不是真实持仓"）。
  状态不是 `COMPLETED` 显示该状态，没有这一段显示"未生成"。
  `counts.blocked > 0` → `N/M 个代码数据阻断，未检查`（M = `counts.symbols`）；缺键写"未知"。

### 4. 数据状态

- 信号日、价格截止、最早可下单日、生成时间、run_id、市场状态（注明"沿用现有 regime"）。
- DEGRADED 原因：`data_health.news`（顶层）；`digest.data_health.market_context`（CNN、VIX 不可用）；
  `digest.data_health.technical`（大盘 / 板块 / 个股缺数）。没有 `digest` 的旧格式或找不到原因 → "原因未知"。
  旧格式只要顶层 `data_health.news` 有降级信息就列新闻原因；一条原因都找不到才写"原因未知"。

## 改动

1. `src/quant_system/decision/daily_summary.py`：`load_daily_summary(data_root, session, now_utc)` 读文件并返回普通 dict（级别、状态句、各块数据）；规则部分是纯函数。
2. `apps/decision_dashboard.py`：`_render_daily_summary` 只画；新标签和改名；`_latest_json` 跳过坏文件。没有任何日报目录时的早退分支不变。
3. 测试 `tests/unit/test_daily_summary.py`（合成文件和临时 SQLite）：每条状态规则、黄色同时出现、绿色的全部前提；
   `gate` / `research` 类阻断；阻断后成功、成功后阻断；较新的单独 `positions.json`；SKIPPED；补录成交后；缺价和拆股行；
   日志库不存在时不被创建、表不存在、卖超；坏 JSON；底稿的选取、BLOCKED、旧标记；恐慌段缺失 / UNAVAILABLE；旧格式；按生成时间而不是修改时间选取。
   AppTest：第一个标签是"今日结论"，红 / 黄 / 绿各渲染一次无异常。现有标签数量断言同步改。
4. `docs/daily-runbook.zh.md`、`docs/daily-runbook.md`、`docs/daily-workbench.md` 的标签说明同步改。

## 不做

轮动、大盘开关、移动止损、Claude 评论、Telegram 改动、事件日历、把风险底稿加进自动任务。
已知限制：阻断报告自己写盘失败时，页面看不到那次阻断，只能靠"旧报告"提示。

## 验收

相关测试、全量测试和 `ruff check` 通过；不运行 `ruff format`；本页不写数据库和报告。
Haiku 截图：真实数据 2026-12-24（绿，日志里没有持仓）、2026-11-03（黄，旧报告；当天阻断早于后来的主日报，所以不红）；
红色用临时 `QUANT_DATA_DIR`（只放一份阻断 `digest.json`）。
