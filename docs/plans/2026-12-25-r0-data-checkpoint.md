# 检查点 R0：研究数据

路线图第 3 步。主计划：[保守轮动](2026-12-12-conservative-rotation.md)（v3.1、D1–D4 和两处补写，用户 2026-12-25 批准）。
状态：已完成（2026-12-25），结果见主计划的 Checkpoint R0。计划审查 15 条、代码审查 7 条全部采纳。本步只准备和检查数据，**不产出任何策略收益结果**，不运行 `exit-study`。

## 已核实的事实（2026-12-25）

- HYG、IEF、SOXL、SOXS、^VIX3M 的 raw 从 2021-01-04 开始；12 只板块 ETF、SPY、QQQ、^VIX 从 2009-01-02 开始。
- 12 只 ETF 和 SPY 共缺 35 根日线（VNQ、XLP 各 6，XLU 5，VOX、XLV 各 4，XLK 3，XLB、XLF 各 2，SOXX、XLI、SPY 各 1）。
  重新抓取时 Yahoo 这些日期都有数据。原因：`auto_adjust` 相乘后 High 比 Close 低（或 Low 高于 Open）约 1e-16（相对值，实测最大 1.7e-16），
  `ingestion/yahoo.py::_normalize_symbol` 的严格比较把好 K 线当坏行丢掉。每次抓取丢的日期还不一样。
- 主计划规定缺一根就让整个窗口不可用（不改）。后果：dev 期（2010-03-01..2019-12-31）`composite_rank` 只有 34% 的交易日可用，
  `composite_rank_change20` 27%（2013 年为 0），breadth 64%。**不先修这个，R2 的结果没有意义。**
- 现有测试 `test_adapter_rejects_tiny_ohlc_violations_before_domain_validation` 拒绝 1e-9 的偏差（相对 1e-11），这条保留。
- ^VIX 在 2026-12-24 的开高低，Yahoo 目前返回 0（收盘 14.82）。这根会被正确丢掉，于是快照因 `stale:^VIX` 被拦。
- `strategy/trend_gate.py` 还不存在；接缝检查需要两个大盘开关的原始条件。

## 改动

### 1. 适配器容忍浮点误差（`ingestion/yahoo.py`）

- 开高低收都是有限正数时，若 `high` 低于 `max(open, close)`、或 `low` 高于 `min(open, close)`，且偏差 ≤ `1e-12 × 该边界价`，
  把 `high` / `low` 设为该边界；超出的照旧丢掉。`open`、`close` 永远不改。
- 版本 `adapter-5` → `adapter-6`（AGENTS.md：适配器行为变化要改版本）。领域模型的严格校验不改。
- 测试（固定数值）：实际抓到的一根 1e-16 偏差的 K 线被保留且通过 `DailyPrice` 校验，high 和 low 各一例；1e-9 的旧测试不改且通过；
  版本断言改为 6。
  另加大价格一例（30 万以上，SOXS 的历史复权价）和略高于 1e-12 的拒绝一例。

### 2. 快照可指定截止日（`ingestion/snapshots.py`、`cli.py price-snapshot`）

- `create_price_snapshot(..., end: date | None = None)` 和 `--end`。默认仍是最近一个已完成交易日。
  晚于它、早于 `start`、或不是 NYSE 交易日 → 报错。所有"缺尾部就拦下"的规则按这个 `end` 执行。
- `fetched_at` 仍是真实抓取时间。测试：`end` 之后的 K 线不进快照；非法 `end` 报错；默认行为不变。

### 3. 开关的原始条件（新文件 `strategy/trend_gate.py`）

- 只写主计划 R2.1 的**原始条件**纯函数，R2 直接复用；状态机、进场许可都不写。
- `raw_market_gate` / `raw_semis_gate`，变体 G1 / G2。每个交易日返回各分项布尔列（close 对 MA200 的大于和小于、
  `ma200_slope20` 的大于 0 和小于 0、breadth ≥ 0.5、close 对 MA50 的大于和小于、`credit_ratio` 对 `credit_ratio_ma50` 的大于和小于、
  `vix_term` > 1 在最近 5 日中 ≥ 3 日）、`inputs_available` 和 `raw_state`（`UP` / `DOWN` / `UNCLEAR`）。
- t 日任一输入缺失 → 分项和状态都是缺失值，不能变成 False。G2 只要求 t 日的输入可用；5 日窗口里缺的那天当作"不大于 1"
  （主计划：读不到的指标当作条件不成立）。
- 等号按主计划字面处理：`>`、`<` 不含相等，`breadth >= 0.5` 含相等。G2 的 DOWN 附加条件只在价格判为 UNCLEAR 时生效：
  价格判 UP 但信用条件不过、同时 VIX 条件成立 → UNCLEAR，不是 DOWN。
- 测试：每个分支手工构造一例、边界相等、逐个输入缺失、G2 的 3/5 日规则和窗口内缺值、上面的优先级、未来行打乱、
  截断测试（删掉 t 之后的行，t 的结果不变）。

### 4. 数据检查命令（新文件 `backtest/data_gate.py`，`quant backtest data-gate --snapshot-run-id <id>`）

写 `data/reports/data_gate/<id>/{data_gate.json,data_gate.md}`。只读 raw 和快照，不联网。
DuckDB 用单独的 `data/db/data_gate.duckdb`（同 `exit-study` 的做法），不碰 `analytics.duckdb`。

**数据检查表**（快照里每只代码）：首日、末日、行数、缺失的交易日（直接读 `manifest.json`，不重算）、`price_quality_mask` 不通过的占比。
适配器会先丢坏行，所以"坏 K 线占比" = （缺失交易日 + mask 不通过行）/ 首末之间的交易日数。

**拆股检查**（SOXL、SOXS）：快照里 `split_factor != 1` 的每一天，复权后单日涨跌绝对值 < 50%。
另在代码里固定一份已知拆股日清单：SOXL 2021-03-02；SOXS 2022-03-28、2024-04-15、2026-03-05、2026-07-15（来自现有 raw）。
清单日缺 K 线、缺拆股记录，或涨跌 ≥ 50%，都算失败。2021 年前（Direxion 公告；2019、2020 两次只看到搜索摘要，建快照后与 Yahoo 的拆股记录互核）：
SOXL 2015-05-20；SOXS 2015-05-20、2017-05-01、2019-06-28、2020-08-28。
另列出非拆股日涨跌 ≥ 50% 的日期，只供人工看，不判失败（三倍 ETF 真的会这样）。

**G2 去留**：`^VIX3M` 首日晚于 2010-03-01 → 去掉 G2。

**规则输入可用率**：dev 期内按年列出 `composite_rank`、`composite_rank_change20`、breadth、G1、G2 可用的交易日占比。只报可用率，不报收益。

**接缝检查**：同一段交易日（快照的 start..end），一边读 raw（和日常扫描同样的去重，`available_at_utc` 和 `fetched_at_utc` 都 ≤ 快照的 `fetched_at`，这样以后重跑结果不变），
一边读快照。两边都走同一套函数：`prepare_session_bars` → `build_technical_features` → 按代码逐只 `mask_gap_features`，
`build_relative_strength_features`，`build_risk_appetite_features`，第 3 项的原始条件。报告：
- 每个 R0.3 特征的最大绝对差和出现的日期、代码；
- 主计划列出的每个规则输入，两边不同的交易日数和前 20 个日期：G1/G2 两个开关的**每个分项**和原始状态、`composite_rank <= 3`、
  `composite_rank_change20` 的符号（负 / 零 / 正）、`composite_rank > 6`、`absolute_filter`、`close > MA50`、`breadth >= 0.5`。
  可用性先由源数值算出，缺失不能当成 False。
  每个输入分开报三个数：两边都可用的交易日、数值判断不同、只有一边可用。两边都不可用算相同。
  dev 期内任一输入两边都可用的交易日为 0 → 命令报错退出，防止"全是空值所以没有差异"。
- 每只代码的 raw / 快照收盘价比值：最大偏离、比值变化超过 1e-6 的台阶数，以及 raw 涉及的抓取批次数。
- 报告写明：为 0 只代表当下。raw 多数是近期一次抓的，看不出以后逐次除息积累的接缝。
- `differing_sessions` 是任一输入不同（含只有一边可用）的交易日并集；另给出只含数值判断不同的并集。前者为 0 → `live_input_path: raw`；否则 → `blocked_until_amendment`
  （R4 的开关和轮动代码先不能写，等主计划修订；不影响 R1、R2 研究）。
- 某只代码在 raw 里开始得更晚，不特殊处理，照实算不同。

集成测试（AGENTS.md）：固定 K 线 → raw Parquet 和快照 → DuckDB → 特征 → 规则输入 → JSON。三例：两边一致为 0；
raw 某段整体乘 0.99 造出接缝，能报出不同；raw 缺一根，算作不同并计入"可用性不同"。每个规则输入都要有断言。
单元测试：拆股未复权、拆股日缺 K 线、缺失数和坏 K 线占比、G2 去留的边界日、按年可用率、全空值报错、`live_input_path` 两种结果。

## 执行

实作在独立副本里做（launchd 每 60 秒从主工作区运行代码），审查通过后才放进主工作区。
2026-12-25 休市，下一次会更新价格的任务最早在 12-28 22:30 JST（盘前任务）；第 1–3 步要在那之前做完。

1. 补 raw：`quant data update-prices --symbols 'HYG,IEF,SOXL,SOXS,^VIX3M' --backfill-start 2009-01-01`。
   只新增，不改旧文件；执行前后对比已有 Parquet 文件的清单和哈希。
   **不补 12 只 ETF 和 SPY 的旧缺口**：它们的 raw 是 12-04 抓的，之后有除息，现在补进去的 K 线会比前后两天低最多 0.83%，
   而 ≤2% 的差异以后不会被改掉。缺口最晚在 2019-02-08，不影响现在的日常判断。研究只用快照，不受影响。
2. 建快照，起点 2009-01-01：12 只 ETF、SPY、QQQ、HYG、IEF、^VIX、^VIX3M、SOXL、SOXS，加 `backtest_core.yaml` 全部个股。一次抓完。
   先不带 `--end`；若只因 `stale:^VIX` 被拦，用 `--end 2026-12-23`。其他原因被拦就停下查，不重试超过 1 次。
3. 跑 `data-gate`，我另用独立脚本抽查：首日、缺失数、G1 原始条件、不同交易日数。
4. 结果写回主计划的 "Checkpoint R0"，更新路线图。**停在这里**，R1 研究另行开始。

## 验收

- 12 只 ETF、SPY、QQQ、^VIX 在快照里从 2009-01-02 到截止日不缺交易日；若仍缺，逐根说明原因。
- dev 期 `composite_rank`、`composite_rank_change20`、breadth、G1、G2 可用率为 100%；低于 100% 的逐日说明原因。
- 旧 raw 文件逐个未变；全部测试和 `ruff check` 通过；不运行 `ruff format`；不提交运行数据。
- 新代码不读取、不计算任何策略收益。
