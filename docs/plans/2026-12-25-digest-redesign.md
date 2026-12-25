# 日报改版

用户 2026-12-25 批准："按你的方案改日报"。状态：已完成（2026-12-26）。v2，已由 Sonnet 审查，6 条 must、9 条 should 已采纳。
只改编排和显示，不改策略规则、分数、门禁、`status` 字段的含义和报告里已有的字段。

## 问题（2026-12-24 日报实测）

没有持仓提醒；不解释为什么不能买；57 份日报全是 DEGRADED；全文 17,519 行，约 65% 是核对用 JSON；
摘要里 44 行板块分数排在结论前面；249 个关注里有 77 个没交代；160 只股票都写 `canonical_rules_not_passed`。

## 新的摘要（日报开头和 Telegram 共用 `render_digest_summary`）

```text
美股日报｜信号日 2026-12-24 → 计划进场日 2026-12-28

能不能买：不能。市场红灯：QQQ 收盘 680.84，低于 200 日均线 688.16（差 1.1%）
持仓：交易日志里没有持仓（不等于券商账户为空）
数据：2 只股票无法评估、3 个主题缺数｜长期未接入：新闻、CNN

🌐 大盘
系统技术分：75/100｜市场状态：红灯（RED）
VIX：14.82｜CNN 恐惧与贪婪：未接入

🏭 板块（技术分，满分 100）
最强：通信服务 XLC 95、科技 XLK 80、工业 XLI 75
最弱：…
主题最强：…
主题最弱：…

🎯 关注股入场筛选
本次门禁通过：0
技术条件符合、待确认：0
（有候选时逐个列出，格式不变）
没通过的原因：市场状态不允许 160、昨日没有回调 159、没有确认 81（一只可有多个原因）
覆盖：关注 249 = 完成评估 160 + 无法评估 2 + 待核验 12 + 不在有效名单 75
```

## 规则

1. **能不能买**，按顺序取第一条：
   - BLOCKED / FAILED → 沿用"数据异常，暂停入场建议"和阻断原因。
   - 有 `entry_candidates` → "有 N 个通过本次门禁，按计划和有效期人工复核"。
   - 有 `pending_candidates` → "先别下单：N 个待确认"。
   - 有 `VETOED` / `EXPIRED` → 写明"N 个被风险否决 / N 个订单日已过期"，不落到"没有符合条件"。
   - 完成评估数为 0 → "不能判断：没有完成评估的股票"。市场状态 UNKNOWN → "不能判断：市场状态未知"。
   - RED → "不能。市场红灯：" 加原因；其他 → "没有符合条件的股票"。
   红灯原因：收盘不高于 200 日均线；或在均线上方但 50 日均线 20 日斜率低于下限。任一输入缺失或 NaN → "原因数据缺失"。
2. **持仓**：`DailyDigest` 新增 `positions: dict = {}`（同 `panic_reentry`，旧 JSON 仍能读）。
   按白名单构造：检查日期、`counts`、`market_regime`、每行只有代码、动作、原因、提示。**不含股数、成本、价格、盈亏**，测试断言键集合完全相等。
   提示复用 `daily_summary._hint`（含 `unchecked_sessions`、入场日未核实）。
   - `{}`（没做检查、BLOCKED 日报、旧报告、replay）→ "未检查"。
   - 0 持仓 → "交易日志里没有持仓（不等于券商账户为空）"。
   - 有需处理或有提示的 → "⚠️ N 个要看："，**一只一行**，全部列出（长行会让 Telegram 分页报错）。
   - 全部持有、无提示、市场状态已知 → "N 个，没有触发离场规则"；市场状态未知时加"防御轮换未检查"。
   - 修订版沿用父报告结果，写明"（12-24 收盘检查）"。
3. **数据**："今天的问题"和"长期未接入"都显示，不隐藏。
   - BLOCKED / FAILED → 写 `blocked_reasons`。`news`、`market_context`、`technical` 任一块缺失 → 该块"未检查"。
     只有三块都在且没问题才写"正常"。
   - 长期未接入只认：CNN `UNAVAILABLE` 且原因 `no_observation_before_cutoff`；
     新闻 `news_mode == MANUAL_RESEARCH`、`symbols` 非空、每个渠道 `observation` 为空或其 `reason` 是 `source_not_configured`。
   - 其他都算今天的问题，包括：无法评估的股票（同时数 `status=ASSESSED` 但 `entry_status=UNAVAILABLE` 的）、板块 / 主题缺数、
     VIX 过期或缺失、CNN 过期、新闻其他异常、恐慌小节 BLOCKED / UNAVAILABLE、原因不明的 DEGRADED。
4. **板块**：板块和主题各列最强 3、最弱 3；不足 6 个就全部列在"最强"一行，不重复。`exclude_or_review` 不进榜。缺数的只在数据行报个数。
5. **个股原因**：只对 `ASSESSED` 且 `NOT_CANDIDATE` 的股票，按 `rule_checks` 为假的子规则（忽略 `is_candidate`）；没有为假的就用 `reason`。
   其他状态按 `entry_status` / `reason`。`market_regime_open` 译"市场状态不允许"。译名都放 `decision/labels.py`，补上
   `high_news_risk`、`order_session_expired`、`critical_prices_blocked`、`feature_ready`、`price_quality` 等缺的。
6. **覆盖**：四类相加必须等于总数。

## 文件

- `digest.md`、`digest.json`：路径、不可变和全文内容不变（开头换成新摘要，个股表"原因"列用规则 5）。
- `<日期>.md`、`latest.md`：改用短版 = 标题、时间、新摘要、候选和待确认的计划表、恐慌小节、全文链接。目标 150 行内（候选多时除外）。
  重渲染 prior 的那一支也用短版。BLOCKED 时保留"最近成功报告"链接。
- 已有历史文件不重写。不新增 `digest_audit.md`。

## 改动

1. **先做**：`operations/scheduling.py`、`operations/session_jobs.py`：渲染前查 outbox，`bundle_key` 已有记录就跳过入队；
   `enqueue_pages` 的不可变契约不变。测试：旧文本已 SENT，换渲染器后再 tick，不报错、不重发、后续照常投递。
2. `decision/premarket.py`：在算市场状态处，从同一基准行输出 `regime_inputs`（代码、close、ma200、ma50_slope20、下限；NaN → None）。
3. `decision/digest.py`：`positions`、`DigestMarket.regime_inputs`；`decision/workbench.py` 填入。
4. `decision/digest_reports.py`：摘要、短版。
5. `operations/digest_notifications.py`：第二行只写评估时间；阻断兜底文案加"持仓：未检查"。
6. `decision/labels.py` 补译名。
7. 测试：以上每条规则和分支；旧 digest JSON 能读能渲染；分页；同步修改 `test_scheduled_daily.py`、`test_digest_notifications.py` 里按旧版写的断言。
8. 文档：`docs/daily-workbench.md`、`docs/daily-runbook.zh.md`、`docs/data-contracts.md`。

## 落地方式

LaunchAgent 每 60 秒直接运行主目录代码，所以在独立 worktree 里做完、测完、审完，再一次性放进主目录。

## 不做

- 大盘技术分里 QQQ 跟自己比：会改变分数，单独处理。
- CNN 自动抓取：2026-12-25 复测接口仍返回 HTTP 418。

## 验收

相关测试、全量测试、`ruff check` 通过；不运行 `ruff format`。用 2026-12-24、2026-11-20、2026-11-04 的真实 `digest.json`
在临时目录渲染，不写 `data/`，不发 Telegram。
