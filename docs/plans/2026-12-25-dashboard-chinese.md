# 看板改成中文

用户 2026-12-25 要求：看板里的英文都改成中文。状态：已完成（2026-12-26）。v2，已由 Sonnet 审查，22 条意见已采纳；代码审查和浏览器检查的意见也已并入。
只改显示，不改报告文件、字段名、规则、筛选结果和数字。

## 规则

1. 界面写死的文字全部改中文：页面标题、标签、标题、指标名、提示、筛选框（含 `placeholder="请选择"`）、折叠栏、图表轴名。
2. **数据不动，最后一步才换显示。** 列头用 `st.dataframe(column_config={原列名: 中文})`，不 rename。
   值映射只作用在传给显示的副本上；所有判断、筛选、排序、取列、`value_counts` 都先用原值算完。
   `board_to_rows`、`options_to_rows` 的键和返回值不变。没有译名的列、代码、句子原样显示，不隐藏、不报错。
3. 状态代码显示"中文（原代码）"；`st.metric` 里只放短译名加代码，长说明放 caption。
   `multiselect` 用 `format_func`，内部值不变。图表横轴只用中文，同一张图里的译名不得重复。
4. 小写枚举值（`universe_role`、`tier`、`product_type`、`severity`、`sentiment_label`、`kind`、`primary_reason`、`flags`）也译。
   复合字符串（`research_reason`、`sector_confirmation_reasons`、`*_quality_reasons`、`primary_reason`、`flags`）
   按现有分隔符拆开，只译冒号前的前缀或整词，冒号后的日期、数字、代码保留，只有 `action`、`reversal` 冒号后的代码也译；认不出的原样。
5. 固定英文句子按整句对照翻译：`posture.message`、`next_steps`、2x 的 `notes`（来自 `configs/universe/leverage_overlay_universe.yaml`）。
   对不上的原样显示。新闻标题、公司名、Markdown 报告正文不译。
6. premarket / positions 的 `metadata` 改成两张"项目 / 值"表，各有小标题；值一律 `str()`，`None` 显示"—"；
   dict / list 放折叠栏"原始数据"（JSON）。quality 报告、model rank context、`attention`、`attention_counts` 仍是 JSON，放中文标题的折叠栏。
7. 保留原文：股票代码、命令、文件名、run_id、VIX、SEC、CNN、MA50、IV、2x、Parquet、SQLite 等通用名称。
8. 单位：`stop_pct`、`atm_iv`、`implied_move_pct`、压力测试 `shock` / `total_loss_pct_of_equity`、违规 `limit` / `actual`
   是 0–1 小数，列头写"（小数）"，不写 %。`unrealized_return_pct` 已乘 100，可写 %。数值一律不换算。

## 标签名

今日结论、候选概览、候选股、研究名单、新闻、2x 杠杆、持仓、报告、数据检查、市场情绪、期权、自选。
正文里提到标签名的地方同步改。页面标题：美股每日看板。
无日报分支的内部 key 保持 `sentiment` / `options`，只在 `st.tabs` 处换中文。

## 不能译错的词

| 代码 | 译名 |
|---|---|
| GREEN / YELLOW / RED / UNKNOWN（市场状态） | 绿灯 / 黄灯 / 红灯 / 未知；caption 说明红灯 = 抄底策略不开新仓 |
| ACTIONABLE_CANDIDATE、`actionable_count` | 优先研究（非买入许可） |
| RESEARCH_WATCHLIST | 研究观察 |
| BLOCKED_BUT_INTERESTING | 受限但值得关注（"阻断"只给 BLOCKED） |
| `execution_eligible` | 新闻风控未拦截（没查新闻时也为真） |
| `manual_review_allowed` | 可人工复核 |
| PREPARE_MANUAL_CONDITIONAL_ORDER | 准备人工条件单（仍需盘前检查） |
| ALLOW_MANUAL_REVIEW | 可进入人工复核 |
| NEED_CATALYST_REVIEW | 需先核实催化剂 |
| COMMON_STOCK_PREFERRED | 仅适合观察正股 |
| NO_2X_TRADE | 不做 2x |
| FORMAL_2X_REVIEW | 2x 正式复核项 |
| GENERIC_2X_RISKON_WATCH | 通用 2x 观察（非信号） |
| UNDERLYING_RISKON_WATCH | 正股走强观察 |
| DISABLED / SKIPPED* / UNAVAILABLE* | 未启用 / 跳过 / 不可用 |
| `recommended_action` / `calibration_action` / `action`（2x） | 规则建议 / 校准后建议 / 2x 结论 |
| Calibration candidates | 分档校准名单 |
| 指标 Main | 主策略候选 |
| 情绪表 `source` 列 | 来源/抓取时间 |

## 改动

1. `src/quant_system/decision/labels.py`（新；放 `apps/` 下会在 `streamlit run` 时找不到模块）：
   列名、代码、句子对照表和查找函数。持仓处理标签直接用 `daily_summary._ACTION_LABELS`。
2. `apps/decision_dashboard.py`：套用上面规则；"今日结论"页的英文状态、违规和压力测试列名、`rule`、持仓"原因"列、
   `blocked_reasons` 也在这里映射，不改 `daily_summary.py` 的计算结果（其中写死的标签名除外）。
3. 取值来源（都要覆盖）：`domain/enums.py`；`decision/premarket.py:59-64,227-232,345-391,449,714-774,817-869`；
   `decision/research.py:287-326`；`decision/hierarchy.py:233-266,346-358,412-438`；`strategy/calibration.py:15`；
   `strategy/leverage_overlay.py:58,359-378,476-492`；`decision/leverage.py:580-590`；`decision/positions.py:110-224`；
   `decision/portfolio_risk.py:39-44,202-341`；`decision/panic_scan.py:286-367`；`decision/workbench.py:189,398,539-557`；
   `models/daily_ranker.py:50-170`；`board/sentiment.py:30-105`；`board/options.py`；`ingestion/options.py:294-303`；`sentiment/classifier.py:61-108`。
4. 测试：
   - 更新现有断言（`test_daily_summary.py`、`test_dashboard_views.py`、`test_dashboard_sentiment.py`、`test_dashboard_watchlist.py`）。
   - 未知列 / 代码 / 句子原样显示；复合字符串；HOLD 仍不算需复核；2x 默认筛选仍排除 `NO_LEVERAGE_ATTENTION`；数字不变。
   - 同一字段的译名互不重复；配置里每条 2x note 都有译文。
   - AppTest 用带各类数据的合成报告：标题、标签、指标、筛选框、info / warning / success / caption / markdown / expander、列头里
     没有第 7 条以外的英文单词。
5. 文档 `docs/daily-runbook.zh.md`、`docs/daily-runbook.md`、`docs/daily-workbench.md` 的标签名同步（英文文档写"中文名 (English)"）。

## 验收

相关测试、全量测试、`ruff check` 通过；不运行 `ruff format`。真实数据 2026-12-24、2026-11-20、2026-11-04（有候选和研究）
每个标签都能打开、无异常。Haiku 逐标签看一遍，列出剩下的英文（Streamlit 自带工具栏和菜单不算）。
