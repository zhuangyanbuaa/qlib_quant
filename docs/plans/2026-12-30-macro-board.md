# 宏观数据看板（只显示）

状态：用户 2026-12-30 要求。范围只有 CPI、核心 PCE、非农、失业率、10 年期实际利率。
不含政策利率和点阵图；不进入任何规则、回测或通知。

## 目标

看板新增“宏观”标签页，显示这五项的最新值、前值、变化、发布日和走势图。

## 决定

- **D-M1 数据**：只读已有的 `query_macro_observations(cutoff_utc=...)`，不新增存储、适配器或依赖。
  `configs/sources/macro.yaml` 只加一条 `CPIAUCNS`（未季调 CPI）：release_id 10、发布名、时间、时区、
  units、stale_after_days 与 `CPIAUCSL` 相同。公开报道的 CPI 同比用未季调指数，环比用季调指数。
- **D-M2 指标**（顺序即显示顺序）：

  | key | 名称 | 序列 | 算法 | 单位 |
  |---|---|---|---|---|
  | cpi_yoy | CPI 同比 | CPIAUCNS | 同比 | % |
  | cpi_mom | CPI 环比（季调） | CPIAUCSL | 环比 | % |
  | core_pce_yoy | 核心 PCE 同比 | PCEPILFE | 同比 | % |
  | core_pce_mom | 核心 PCE 环比 | PCEPILFE | 环比 | % |
  | payrolls_change | 非农新增就业 | PAYEMS | 本月减上月，除以 10 | 万人 |
  | unemployment | 失业率 | UNRATE | 原值 | % |
  | real_10y | 10 年期实际利率 | DFII10 | 原值 | % |

- **D-M3 月份必须严格对应**：环比和差值只用上一个日历月，同比只用去年同月。基期缺失、为 null，
  或作除数时为 0，结果就是 null，绝不用最近的月份代替。
- **D-M4 最新一期**：取该序列最后一个 value 非 null 的 observation_date。它算不出结果时显示“缺失”，
  不退回更早的月份。前值：月度序列取上一个日历月的计算结果；日度序列取上一个有值的日期。
  前值缺失时，变化也为 null。月度序列若在最新有值月份之后还有 value 为 null 的月份，`flags` 加
  `latest_period_missing`，状态列显示“最新月缺失”；日度序列不加（假日本来就是 null）。历史值都用截止时间可见的最新修订版。
- **D-M5 过期**：沿用 `macro-latest` 的算法：`cutoff - max(released_at_utc) > stale_after_days`。
  `DFII10` 的 `stale_after_days` 由 7 改为 10：每周抓取遇到提前收盘或周五休市时，7 天会误报。
  财经日历里 H.15 发布日程的过期天数随之变为 10，可以接受。
- **D-M6 输出**：`reports/macro/<session>/macro.json`，写法照 `board/industry.py`。顶层
  `cutoff_utc`、`session`、`series`、`missing`。每项：`key`、`name`、`series_id`、`units`、`value`、
  `period`、`previous_value`、`change`、`released_date`（最新一期那行的 released_at_utc 换成纽约日期）、
  `stale`、`flags`（该行 quality_flags）、`source`、`source_version`、`fetched_at_utc`、
  `points`（月度最近 24 个、日度最近 250 个可算的点）。不写 NaN。
- **D-M7 更新频率不变**：FRED 数值仍只在每周最后一个交易日抓取，因为每次都会把全部历史版本追加进 raw。
  页面写明这一点，并给出手动更新命令。看板本身每天重建。

## 步骤

1. `configs/sources/macro.yaml`：加 `CPIAUCNS`（放在 GDP 之后），`DFII10` 过期天数改 10；同步因此失败的现有测试。
2. 新建 `src/quant_system/board/macro.py`：`build_board(analytics, config, *, cutoff)` 和 `write_board`。
   cutoff 没有时区时报错。
3. `operations/info_sources.py`：加 `macro_board(settings, *, now_utc=None)`，写法照 `events_calendar`；
   `operations/info_refresh.py`：`STEPS` 的 boards 阶段在 `events_calendar` 后加 `macro_board`。
4. `cli.py`：加 `quant data macro-board --as-of`，写法照 `events calendar`。
5. `apps/decision_dashboard.py`：
   - `_macro_sessions`、`available_views` 的 `macro` / `macro_sessions`、“宏观”标签页（放在“财经日历”后），
     没有日报时的备用标签页同样加上。
   - 表格列：指标、最新值、单位、期间、前值、变化、发布日、状态（缺失 / 过期）。实际利率的期间显示到日，其余显示到月。
     百分比和失业率 1 位小数，实际利率 2 位，非农 1 位（万人）。
   - 每个至少有 3 个点的指标画一张折线图，每行 3 张。
   - 说明文字：数据截止时间；仅供显示，没有规则读取；数值每周最后一个交易日更新，
     手动更新用 `quant data fred-backfill` 和 `quant data macro-board`；某月未公布时，
     依赖它的同比、环比显示为空；来源 FRED。
   - 全部缺失时提示配置 `QUANT_FRED_API_KEY`。没有文件时 `st.info`；文件损坏时 `st.error`，不崩溃。
6. 测试同步：`test_layer_boundaries.py` 的 `MACRO_NAMES` 加 `"board.macro"`；`test_dashboard_watchlist.py`
   的标签页数 14 改 15；`test_labels.py` 的 `ALLOWED` 加 CPI、PCE、FRED 等必要词，并让该测试渲染一份 `macro.json`。
7. 文档：两份 `daily-runbook` 的看板和命令部分各加一段；`docs/ROADMAP.md` 计划清单加一行。

## 测试

- 同比、环比、非农差值和单位正确（手写小样本，经 Parquet → DuckDB → 看板）。
- 中间缺一个月或该月为 null：受影响的环比、同比为 null，不用邻近月份。
- 截止时间早于某次修订或发布时，只看到旧版本；截止前没有数据时为“缺失”。
- 过期边界；空库时全部缺失，且能写出合法 JSON。
- 刷新步骤包含 `macro_board`；端到端冒烟产出 `macro.json`。
- 标签页：正常、全部缺失、损坏文件、没有日报四种情况。
- 全量 `uv run pytest -q` 和 `uv run ruff check` 通过。

## 限制

- 工作区里有未提交的 GEX/DIX 改动，且涉及同样的文件。只做增量修改，不还原、不整理、不提交。
- 不联网，不读写真实 `data/`。

## 审查记录

第 1 轮（Sonnet，4 条 should-fix，全部采纳，verdict: pass）：DFII10 过期误报（D-M5）；最新月为 null 时
静默显示旧月（D-M4，仅限月度）；标签页数断言；无英文测试的白名单。`CPIAUCNS` 已由审查者在 FRED 公开页面核实。

第 2 轮，代码审查（Sonnet，4 条 should-fix，全部采纳，verdict: pass）：缺月处折线断开；“变化”用显示的数字相减；
补纽约日期、图表点数门槛和默认最新一天的测试。浏览器检查（示例数据）通过。真实 FRED 数据未验证。
