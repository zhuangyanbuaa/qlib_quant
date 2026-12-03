# 右侧结构交易：统一计划（v4，已合并四轮交叉审查）

> 按任务逐个执行。每个 Phase 末尾是检查点：停下，贴证据，等用户确认后再继续。
> 不提交、不推送、不扩大范围。联网下载已由用户预先批准（2026-12-03），但仍须遵守现有限流和调用预算，不得调高预算。
> 规格原文见 `docs/panic-reentry-spec.md`；与本计划冲突时以本计划为准，偏离处标 **[偏离]**。
> 每个检查点都要跑现有冒烟测试和全量测试。

**目标：** 用一套共享的「价格结构 + 右侧触发」引擎，解决现有策略几乎不出信号的问题，并加入恐慌后再入场。

- 信号 ETF 处于恐慌入场窗口 → **恐慌再入场** `panic_reentry`。
- 否则大盘 GREEN / YELLOW → **趋势回调延续** `trend_pullback`，用右侧触发替换 buy-the-dip 的 RSI / ATR 深度窗口。
- 否则（RED 且无恐慌窗口）**不出新信号**。这是有意的，检查点 6 会报告这段时间的「等待代价」。
- buy-the-dip 代码不动，作为对照基准。

**用户决定（2026-12-03）：**

- **U1**：右侧触发替换 buy-the-dip 的入场逻辑，旧规则保留为对照。
- **U2**：只出信号，不模拟资金，结果用收益率和 R 倍数表示，无初始持仓。
- **U3**：回测用固定的代表性篮子（Task 1.0），包括 NVDA、GOOGL、MSFT 等科技市值龙头，以及其他主要板块的龙头股；
  每日扫描覆盖全部候补。
- **U4**：数据下载预先批准。
- **U5**：不做 SOXL。
- **U6**：不拆 repo，用测试强制「策略层不导入下载层」。

**背景（2026-12-03 在本地验证）：**

- buy-the-dip 诊断（238 只，2022-01 至 2026-12）：
  - 主要卡点：RSI ≤ 45（单独卡掉 7140 个样本日）、ATR 回撤 ≤ 3（单独卡掉 3236 个）；
  - 次日确认只有 29% 通过；
  - 红灯期全关：2022 年候选为 0，2026-12 为 0。
- `^VIX` 在 2026-11-20 收盘 35.89。本地价格从 2021-01-04 开始；`--full-refresh` 不能往前回填（`prices.py:147,194,412`）。
- `company_events` 为 0 行。SEC 适配器只读 `filings.recent`，不解析 `items`，所有事件都写成 `SEC_FILING`（`news.py:263`）。
  外层只有一次 `event_guard.call`（`news.py:203`）。SEC 预算：每秒 5 次、每天 200 次。
- 在 strategy / features / backtest / models / decision / domain / storage / quality 中，
  只有 `decision/workbench.py:27` 导入下载层（`select_market_context`）。
- `critical_prices_available`（`features/point_in_time.py:82`）只覆盖 SPY、QQQ 和基准，不含信号 ETF。
- ML 排序依赖 buy-the-dip 候选生成的数据集。

**本计划不做：** SOXL；资金与组合模拟；改 ML 排序；HY OAS；读取真实持仓；`pre_earn_trim`；「t 日收盘成交」对照；
`trend_pullback` 的事件窗口；walk-forward 选参（样本不足，改为按时期的描述性报告）；FOMC 窗口（推迟到 Phase 7）。

---

## Phase 0：下载层与策略层的边界

### Task 0.1 迁出 `select_market_context`

- `MarketContextSettings`、`VIX_VIEW_VERSION`、`_utc` 移到 `domain/market_context.py`（已存在）。
- `select_market_context` 与 `_digest_value` 移到 `decision/market_context.py`（新增）。
- `ingestion/market_context.py` 改为从 `domain/` 导入这些共享项，不保留对 `select_market_context` 的转发。
  迁出后变成未使用的导入要清理，例如 `DigestValue`、`NyseSessionClock`、`price_quality_mask`、`DuckDBAnalytics`。
- 更新导入处：
  - `decision/workbench.py`；
  - `operations/pipeline.py`：导入拆成两处，`collect_market_context` 和 `load_market_context_settings` 仍从 ingestion 导入，
    `select_market_context` 改从 `decision.market_context` 导入；
  - `tests/unit/test_market_context.py`。
  - `cli.py` 只导入 `import_manual_cnn`，不需要改。
- 行为不变。验收：`ruff check src tests scripts` 全绿，`tests/unit/test_market_context.py` 通过。

### Task 0.2 边界测试

新增 `tests/unit/test_layer_boundaries.py`：

- 用 `ast` 扫描 `src/quant_system/{strategy,features,backtest,models,decision,domain,storage,quality}` 下所有文件的 import，
  包括函数内导入和相对导入（相对导入要解析成绝对模块名）。
- 判定规则：
  - `Import`：检查每个 `alias.name`；
  - `ImportFrom`：同时检查 `module`，以及 `module + "." + alias.name`，以捕获 `from quant_system import ingestion` 这种写法；
  - `TYPE_CHECKING` 块内的导入也算。
  - 结果为 `quant_system.ingestion` 或以 `quant_system.ingestion.` 开头 → 失败。
- 反例测试：对内联源码运行扫描函数，下面 5 种写法都必须报错：
  - `import quant_system.ingestion.x`
  - `from quant_system.ingestion.x import y`
  - `from quant_system import ingestion`
  - 相对导入 `from ..ingestion import x`
  - 函数内导入
- 测试中注明局限：只检查直接导入，不检查传递依赖。

### 检查点 0

贴：边界测试结果（含反例）、全量测试与冒烟测试结果。

---

## Phase 1：回测篮子与价格回填

### Task 1.0 `configs/strategy/sector_signal_map.yaml` 与 `configs/universe/backtest_core.yaml`

**`sector_signal_map.yaml`**：板块到信号 ETF 的唯一映射，回测和扫描共用。

| 板块 | 信号 ETF |
|---|---|
| semiconductors | SOXX |
| technology | XLK |
| communication | VOX |
| consumer_discretionary | XLY |
| consumer_staples | XLP |
| health_care | XLV |
| financials | XLF |
| industrials | XLI |
| energy | XLE |
| utilities | XLU |
| materials | XLB |
| real_estate | VNQ |
| default | QQQ |

VOX 和 VNQ 都在 2004 年上市，覆盖整个回测区间，不需要中途切换 ETF。
另有一张 `theme → sector` 表供扫描使用，没有 theme 的标的用 `default`。

**`backtest_core.yaml`**（`universe_type: RESEARCH_BACKTEST_BASKET`）：每个成员有 `symbol`、`sector`、`basket`、`selection_note`，
以及 `corporate_actions: [{date, type}]`。

- **篮子 A：当前龙头**。2026 年回头看选出的赢家，有幸存者偏差。
- **篮子 B：2010 年龙头**。包括后来跑输的公司，用来对冲 A 的偏差。
- **主结论必须在 A 和 B 上都成立。**
- 初始名单如下。执行时先打印，用户确认后再下载；B 的名单要用 2010 年底的市值核对。

| 板块 | 篮子 A | 篮子 B |
|---|---|---|
| semiconductors | NVDA, AVGO, AMD, MU | INTC, QCOM, TXN |
| technology | MSFT, AAPL, ORCL | IBM, CSCO, HPQ |
| communication | GOOGL, META | T, VZ |
| consumer_discretionary | AMZN, TSLA, HD | MCD, F |
| consumer_staples | WMT, COST, PG | KO, PM |
| health_care | LLY, UNH, JNJ | PFE, MRK |
| financials | JPM, BRK-B, V | BAC, C, WFC |
| industrials | CAT, UNP | MMM, BA |
| energy | XOM, CVX | SLB, COP |
| utilities | NEE | DUK, SO |
| materials | APD | NEM |
| real_estate | PLD | SPG |

**分拆处理**：Yahoo 的调整价不处理分拆，会留下虚假的价格断崖。

- `corporate_actions` 记录已知的分拆，包括：
  - IBM：Kyndryl 2021-11
  - PFE：Viatris 2020-11
  - MRK：Organon 2021-06
  - HPQ：HPE 2015-11
  - COP：PSX 2012-05
  - T：WarnerMedia 2022-04
  - MMM：Solventum 2024-04
  - JNJ：Kenvue 2023-08
  - PFE：Zoetis 2013-06
  - SPG：Washington Prime 2014-05
  - LLY：Elanco 2018-03
  - APD：Versum 2016-10
  - HPQ：与 Micro Focus 的软件业务剥离合并 2017-09
- 日期凭记忆整理，执行时用 Task 1.2 的检测逐个核对，并交用户确认每个成员的分拆史。
- 回测在分拆日前后各 5 个交易日内，不出该标的的新信号；持有中的信号按分拆前一日收盘强制离场，标为 `corporate_action`。

**自参照**：NVDA 在 SOXX 中、AAPL / MSFT 在 XLK 中、AMZN / TSLA 在 XLY 中权重很大，个股的相对强度和恐慌信号会部分自我参照，报告中要标注。

### Task 1.1 回填代码

文件：`ingestion/prices.py`、`cli.py`、`tests/integration/test_price_update_service.py`。

- `update-prices --backfill-start DATE`：必须与 `--symbols` 一起用，起点 = `min(已存最早交易日, DATE)`。
  `_build_batches` 和 `prices.py:194` 的拆股重抓路径都要遵守；core_symbols 照常并入。
- 把「已存最早交易日」传入 `_to_records`：早于它的新 bar 在 `quality_flags` 中追加 `historical_backfill`。
  这是写入行为的变化，按 AGENTS 规则**更新价格源的 `source_version`**，并用固定 fixture 测试。
- 重叠段沿用 ≤2% 不写、>2% 写修订的规则。
- 测试：只新增更早的 bar；重叠且无差异的 bar 不写；不带 `--symbols` 时报错；标记正确；拆股路径也使用新起点。

### Task 1.2 执行回填（已批准）

- 对象：`^VIX`、QQQ、SPY、SOXX、VOX、VNQ、XLK、XLF、XLV、XLY、XLP、XLE、XLI、XLU、XLB，以及 `backtest_core.yaml` 的全部成员，共约 70 个标的。
- `--backfill-start 2009-01-01`，分批执行，不超过 `daily_call_budget`。
- 检查：
  - 打印每个标的的起止日期和行数。晚上市的 META（2012-05）和 TSLA（2010-06）由现有的 `min_periods=200` 自然处理预热。
  - **口径检查**：在重叠段，把本次抓到的 close 与已存最新版本逐日求比值，看比值的「最大值 − 最小值」。
    ETF 阈值 1.5%，个股 1%。超过阈值 → 停下报告，不修数据。
  - 跑 `split_basis_mismatches`，窗口为全区间。
  - 列出单日 |收益| > 6% 的 bar，以及 `adj_close / close` 比值单日变化 > 2% 的日子，对照 `corporate_actions` 人工核对。

### Task 1.2 执行结果（2026-12-04）

- 68 个标的回填完成，共 3 次调用。META、TSLA、AVGO 从上市日开始；各标的零星丢弃 1–11 行无效 bar，造成缺口。
- **口径检查未通过**：
  - 28 个高分红标的的新旧复权口径偏差在 1–3.3%（≤2% 的重抓数据按规则不写入，新旧口径因此混在同一条序列中）。
  - SOXX 的 2026-11-03 在 cutoff 2026-12-02 下仍是拆股前口径（相差 3 倍）。修订版本是今天才写入的，所以截止日早于今天的回测看不到。
- 按事先写好的备选方案，回测改用 Task 1.2b 的一致快照。每日扫描继续读 DuckDB，因为最新版本已经修正。
- **分拆核对**：HPQ 2015-11-02（+13%）、T 2022-04-11（+7.7%）、MMM 2024-04-01（+6%）有明显的人造跳变；
  其余 10 条在 ±3 个交易日内的最大涨跌 ≤ 3.5%，Yahoo 已调整或影响很小。全部标为 verified，T 的日期更正为 2022-04-11。

### Task 1.2b 研究用价格快照（回测专用）

文件：`ingestion/prices.py`（或新增 `ingestion/snapshots.py`）、`cli.py`、`storage/snapshots.py`（读取端，供回测使用）、
`backtest/workflow.py` 的 `load_feature_history`、测试。

- CLI `data price-snapshot --symbols ... --start DATE`：
  - 经由现有 Yahoo 适配器和现有的限流、预算、guard，一次性抓取完整区间；
  - **把所有 bar 都写入**（不做 ≤2% 去重），路径为 `data/research/price_snapshots/<run_id>/prices.parquet`，再写一个 `manifest.json`；
  - 列与 raw 日线一致，带全套元数据，`quality_flags` 加 `research_snapshot`；`available_at_utc` 沿用逐交易日的推断规则；
  - 写完之后不再修改，重做就生成新的 run_id。
- 读取端：`load_feature_history(..., snapshot_run_id=None)`。
  - 指定快照时，价格从快照读取，仍然只取 `available_at_utc ≤ cutoff` 的行，其余处理（特征、生命周期、关键价格门）与原来相同；
  - 不指定时，行为完全不变。
- 本计划中所有研究回测（Phase 2b、3.8、5.4、6、7）都传 `--snapshot RUN_ID`，报告中写明使用的快照 run_id。
  每日扫描不使用快照。
- 已知限制：快照使用抓取当天的复权因子（全仓库已有的限制）。
- 测试：快照写入全部 bar、元数据齐全；快照目录不覆盖已有文件；读取端遵守 cutoff；不指定快照时行为不变（回归测试）。
- 执行：对 68 个标的建立快照，从 2009-01-01 开始。之后列出：
  - 单日 |收益| > 25% 的个股 bar，人工检查是否为数据错误；
  - 快照与 DuckDB 最新版本的口径偏差，仅作记录。

### 检查点 1

贴：数据范围、口径检查、拆股检查、大幅波动核对表、快照 run_id、冒烟测试与全量测试结果。

---

## Phase 2：共享结构层

文件：`features/structure.py`（新增）、`features/technical.py`、`tests/unit/test_structure.py`。

- **复用** `build_technical_features` 的 `ma*`、`ma50_slope20`、`atr20` 等列。
- 新增列：
  - `atr14`：把 `_average_true_range` 公开为 `average_true_range`，保留旧名作为别名；
  - `ma20_slope5 = ma20_t − ma20_{t−5}`；
  - `vol_ma20_t = mean(volume_{t−20..t−1})`，不含 t；
  - `lower_wick_ratio = (min(open, close) − low) / (high − low)`，零振幅时为 0；
  - `drawdown60 = 1 − close_t / max(high_{t−59..t})`。
- **已确认摆动点**（L 默认 3），t 日确认 t−L 日：
  - 低点：`low_{t−L} < min(左侧 L 天)` 且 `≤ min(右侧 L 天)`；高点对称。
  - 窗口 [t−2L, t] 内若有缺失的交易日（按 `NyseSessionClock` 校验），该摆动点不成立。
  - 输出值、日期和确认日；函数 `confirmed_pivots(frame, symbol, as_of)` 返回截至 as_of 已确认的全部摆动点。
- 测试：未来打乱（t 之后的行替换为随机值，t 及之前的输出逐值不变）；摆动点在 t−L 日不可见、在 t 日可见；平台低点；零振幅；窗口内缺 bar。

### 检查点 2

贴：测试结果；SOXX 2020-02 至 2020-06 的摆动点列表；冒烟测试结果。

---

## Phase 2b：支撑阻力价位表 `levels`（2026-12-04 用户追加，已合并一轮审查）

规格原文：`docs/support-resistance-spec.md`（下称「价位规格」）。与本计划冲突时以本计划为准。

**目标：** 先实现价位表，并证明这些价位真的有用。检验通过后，Phase 3 和 Phase 5 中的部分价位改从价位表获取；
检验不通过，则保持 Phase 2 的写法，价位表只作为扫描报告中的参考信息。

文件：`features/levels.py`（新增）、`configs/strategy/levels.yaml`、配置模型、`tests/unit/test_levels.py`、
`backtest/levels_validation.py`（新增）。

### 裁定

1. **价格口径**：与 `build_technical_features` 相同（repo 只存调整后价格，`auto_adjust=True`）。
   整段回放使用最终调整价，历史价位隐含 t 日之后的分红调整因子。这是全仓库已有的限制，在报告中声明。
2. **来源**：
   - `pivot`、`flip`、`range`、`ma` 四种。
   - **去掉 `round`（整数关口）**：整数关口必须基于名义价格，而 repo 没有存未复权价格。**[偏离]**
   - 均线使用 repo 现有的 `ma20 / ma50 / ma200`，权重 2 / 2 / 3。**[偏离]** 价位规格写的是 SMA20 / SMA60 / SMA250；
     SMA60 / SMA250 放进 Phase 7 的敏感性测试。
3. **ATR 与摆动点**：使用 Phase 2 的 `atr14` 和 `confirmed_pivots`。
   **显著性过滤**：t 日确认的摆动点，与「最近一个已确认且已通过过滤的反向摆动点」比较价差，ATR 取确认日 t 的值。
   没有反向点可比时保留。
4. **横盘区间（`range`）**：取以 t 日结束的、满足条件的最长连续段。
   - 段长首次达到 `range_min_days` 那天，生成两个候选点（段内最高价、最低价），`first_seen` 等于这一天。
   - 段继续延长时，候选点的价格随之更新。
   - 段被破坏后，候选点的价格冻结。
5. **持久状态单元是「候选点」，zone 只是每天的聚合视图。**
   - 每个静态候选点（pivot、range）持有自己的状态：价格、来源、`first_seen`、`last_tested`、`touches`、`side`（支撑或阻力）、`flip_count`。
   - **有效突破或跌破**按点判定：点的 `side` 反转、`flip_count` 加 1，来源标签由 `pivot` 或 `range` 改为 `flip`，权重按 3 计。
     同一个价格不会同时作为 pivot 和 flip 重复计权。
   - `flip_count ≥ max_flips` 的点删除。
6. **每日处理顺序**（先判定、后更新，避免区间边界在当天扩张后「突破不了自己」）：
   1. 用 **t−1 日收盘后**的 zone 视图（边界、角色），对 t 日的 bar 判定有效突破或跌破，再判定测试（touch）。同一天既突破又触碰时，只记突破。
   2. 把判定结果写回区间内的每个候选点。
   3. 加入 t 日新确认的候选点，更新横盘区间，清理失效的点。
   4. 重新聚类，生成 t 日的 zone 视图。
   - `confirm_days = 2` 时，第 2 天收盘才确认突破；放量确认的分支只在 `confirm_days ≥ 2` 时起作用，测试用 `confirm_days = 2` 来区分两种确认方式。
7. **`zone_id`**：
   - 由区间内的静态点决定，不受均线影响。
   - 新视图中的每个 zone，继承与它价格重叠最大的前一日 zone 的 id；一个旧 zone 的 id 只能被继承一次；其余 zone 新建 id，取「最早点的 `first_seen` + 中心价」的哈希。
   - 只含均线的 zone 不分配持久 id。
8. **强度公式**（明确括号）：

   ```
   static   = Σ 静态点基础权重 + w_touch × min(touches, touch_cap) + w_vol × vol_ratio
   strength = static × 0.5^(age / half_life) + Σ 均线基础权重
   ```

   - `age` 只由静态点决定。
   - `vol_ratio` 只取 pivot 点（含由 pivot 翻转而来的 flip 点），其他来源记为 0。
   - **只含均线的 zone 最高为 C 级。**
9. **点的生存期只依赖最近 `lookback` 个交易日**：`first_seen` 和所有 touch 都早于 t − lookback 的点删除，窗口外的 touch 不能续命。
   因此价位表只依赖 [t − lookback − 预热期, t] 的数据，回放起点取 as_of − (lookback + 60)，与全历史回放结果严格一致，用测试保证。
10. **数据缺口**：t 日缺 bar 时不处理这一天；窗口内存在缺 bar 时，价位表标为 `stale_levels`，此时 `nearest` 和 `reward_risk` 返回 None。
    下游（Phase 3 和 5）遇到 None 时，按各自的回退规则处理，并记录原因。
11. **分级阈值**：固定为价位规格的默认值 8 / 5。如果之后要按分位数校准，只能使用 2010–2017 年的数据。

### 接口

- `compute_levels(features, symbol, asof) -> DataFrame`，字段按价位规格的「输出接口」一节，另加 `stale_levels`。
- `nearest(levels, side, min_grade)`、`reward_risk(levels, price)`。上方没有阻力时，`reward_risk` 返回 `inf` 并标为 `no_resistance`。
- 回测与扫描调用同一个函数。

### 测试

- 未来打乱：把 t 日之后的数据打乱或删除，t 日的价位表不变。
- 回放起点：「as_of − (lookback + 60) 起回放」与「全历史回放」在 as_of 当天的价位表逐字段相等。
- 显著性过滤；`range` 的确认、延长与冻结。
- 区间边界扩张当天不判定为突破。
- 先突破后触碰的优先级；两种确认方式；假突破记为测试；点级翻转；`max_flips` 删除；生存期窗口。
- pivot 与 flip 不重复计权；`zone_id` 的继承与新建；只含均线的 zone 最高为 C 级；强度公式。
- `stale_levels` 时，`nearest` 和 `reward_risk` 返回 None。
- 冒烟测试：fixture → Parquet → DuckDB → 结构层 → 价位表 → JSON。

### 有效性检验（`backtest/levels_validation.py`，CLI `backtest levels-validation --basket A|B`）

- **样本切分**：参数冻结为默认值。2010–2017 年为标定期（只用来观察，不调参），**2018–2026 年为检验期，判据只看检验期**。
- **事件定义**：
  - 前一日的 high（或 low）没有触及某个 A/B 级 zone，当日触及；方向必须与角色一致：支撑看 low，阻力看 high。
  - 同一个 zone 每 10 个交易日最多计 1 次。
  - 事件的 `grade` 取 **t−1 日收盘后**的值，不能用含事件当天的数据。
- **守住**：未来 10 个交易日内，收盘价没有有效穿过该 zone。
- **对照组**：
  1. 随机价位：同一标的、同一天、同方向、同距离、同宽度，同样要求「首次被触及」才算事件；每个真实事件配 20 个。
  2. 基线：未经聚类和评分的原始显著摆动点，加上相同宽度的区间，用来证明聚类和评分有增量。
- **统计**：bootstrap 按日历月分块，并跨标的聚类；报告差值和 95% 置信区间。
- **其他检验**：
  - 分级单调性；
  - 来源贡献：在**固定的事件集**上，逐个去掉一个来源，做配对比较；
  - 有效突破与假突破之后 10 日的收益对比；
  - 可视化：对 10 个标的和时期（含 2020-03、2022 年、2026-11 的 SOXX 和 NVDA）输出 K 线图加价位表的 PNG，
    写入 `data/reports/levels/<run_id>/`，交用户人工检查。

### 检查点 2b（决策点）

**建议判据**（只看检验期 2018–2026）：在篮子 A 和 B 上同时满足——

- A/B 级 zone 的守住率比随机对照高 **≥ 5 个百分点**，且置信区间不含 0；
- 比原始摆动点基线更高；
- 分级单调。

贴：检验表、来源贡献表、图片路径、回放起点一致性测试结果、冒烟测试结果。

**用户决定**：

- **通过** → 采用价位表：
  - **Phase 3**：
    - setup **创建当天**选定支撑 zone：包含 PL、或下沿在 PL 下方 0.5 × atr14 以内的 B 级以上 zone，记录其 `zone_id` 并冻结。
    - S = min(PL − 0.5 × atr14, 该 zone 下沿 − 0.5 × atr14)；没有合格 zone 或 `stale_levels` 时，回退为 PL − 0.5 × atr14。
    - PL2 出现后，S 只能上移：S = max(S, PL2 − 0.5 × atr14)。
    - **higher_low 触发**额外要求 `reward_risk ≥ 1.5`，不满足的记为 `low_reward_risk`。
      **breakout 触发豁免**这条要求，因为价格此时正处在 K 所在的 zone 内。
    - 拒绝原因分开计数：`chased`、`gap_skip`、`low_reward_risk`、`no_support`（指回退情形，不拒绝信号）。
  - **Phase 5**：
    - 只替换**非 breakout 路径**下的 Z：`B_sym` 每次更新的当天，选取 `B_sym` 上方最近的 B 级以上 zone 作为 Z，冻结其 `zone_id`；
      只有 `B_sym` 再创新低时才重新选取。
    - 没有合格 zone 时，回退为「P = 摆动低点、Z = P ± 0.5 × atr14」。
    - breakout 路径保持 P = `H1_broken`，H1 和 H0 保持摆动点定义。
    - 补一条「价位表与状态机交互」的合成路径测试。
- **不通过** → 保持 Phase 2 的写法，价位表只在扫描报告中作为参考信息展示。

---

## Phase 3：趋势回调延续 `trend_pullback`

文件：`strategy/trend_pullback.py`、`configs/strategy/trend_pullback.yaml`、配置模型、
`strategy/daily_loop.py`（新增）、`backtest/signal_outcomes.py`、对应测试。

### 3.1 过滤（t 日）

- 价格质量：`price_quality_mask` 且 `critical_prices_available`，**并且该标的的信号 ETF 当天有有效 bar**。
- `avg_dollar_volume20 ≥ 2000 万`、`close > ma200`、`ma50_slope20 ≥ −0.02`。
- 相对强度：只对个股，`return60_sym − return60_signal_etf ≥ 0`。ETF 豁免；QQQ 允许出信号。
- 大盘 regime ≠ RED。

### 3.2 Setup 生命周期（每个标的同一时间最多一个 setup，建立后冻结）

**创建**：t 日确认了摆动低点 PL（日期 d_PL），且同时满足：

- 当前没有活跃 setup，也没有未离场的信号；
- T = `[d_PL − 20, d_PL)` 内已确认摆动高点的最大值（**没有 T 就不建 setup**）；
- `(T − PL) / T` ∈ [3%, 20%]；
- `PL > ma200`。

**更新**：

- K = d_PL 之后第一个已确认的摆动高点，出现后冻结。
- PL2 = K 之后第一个已确认的摆动低点。若 PL2 ≤ PL → setup 作废；若 PL2 > PL → 冻结。

**作废**：

- `close < PL`。盘中刺破 PL 但收盘守住不算作废。
- setup 活跃期间的**任何时候**（K 出现之前或之后）确认了新的摆动低点 ≤ PL → 作废，同一天可以用这个新低点重新创建 setup。
- 从 PL 确认起超过 20 个交易日。
- **任何一次触发都会消耗 setup**，不论之后是否被拒（`chased`、`gap_skip`、被路由抑制）。

作废后同一天可以按新的 PL 重新创建 setup。

### 3.3 右侧触发（只认上穿当天）

- **breakout**：K 已存在，`close_t > K`、`close_{t−1} ≤ K`，且 `volume_t ≥ 1.2 × vol_ma20`。
- **higher_low**：PL2 已冻结；从 PL2 的确认日起（含当天）5 个交易日内，首次出现 `close_t > high_{t−1}`。

### 3.4 止损与追高保护

- S = 最近冻结的结构低点（有 PL2 用 PL2，否则用 PL）− 0.5 × `atr14`。
- `(close_t − S) / atr14 > 4` → `chased`。
- t+1 开盘相对 `close_t` 跳空 > 3% → `gap_skip`。
- 入场价 ≤ S → 作废。

### 3.5 信号结果 `evaluate_signal_outcomes`（单入场类策略共用）

- 入场：t+1 开盘价 × (1 + 5 bps)。
- 出场模式：
  - **`common`**：两个策略统一使用 buy-the-dip 现行出场，即持有 5 天、2 × ATR 止损、3 × ATR 目标。
    此时 **R = 2 × atr20**，两个策略口径一致。
  - **`native`**：`trend_pullback` 用 `close < S`、`close < 入场以来最高收盘 − 3 × atr14`、持有满 60 天，R = 入场价 − S。
- 两种模式都另报 `r_structural`（入场价 − S）。
- 出场在收盘判断，次日开盘执行；跳空按开盘价成交。
- 记录字段：`signal_session`、`earliest_order_time_utc`、`entry_session`、`entry_price`、`S`、`exit_signal_session`、
  `exit_session`、`exit_price`、`exit_reason`、`return_pct`、`r_multiple`、`r_structural`、5 / 20 / 60 日前瞻收益。
- 数据截止时未离场的标为 `open`；前瞻窗口不完整的标为 `truncated`。
- **去重**：两个策略都遵守「同一标的同一时间只有一个未离场信号」，有未离场信号期间出现的新信号丢弃。

### 3.6 逐日主循环 `daily_loop.run(bars, events, configs, start, end)`

- 回测和扫描共用这一个逐日循环。每天依次执行：开盘成交 → 出场 → 状态更新 → 路由 → 入场。
- Phase 3 只接入 `trend_pullback`，路由暂时只有 regime 判断；Phase 6 再接入 `panic_reentry`。
- **扫描的回放起点**：`as_of` 往前 400 个交易日。这个范围在本地已有数据内（2021 年起），扫描不依赖回填。
- **回放初始状态**（回测和扫描相同）：所有标的空仓、没有活跃 setup；所有信号层处于「需要重新武装」，
  即 panic 条件必须先不成立至少 1 天才能进入 ALERT。
- 状态是路径依赖的，扫描结果不保证与全历史回测完全一致。处理方式：
  - 扫描 JSON 写出 `replay_start`；
  - 每个回测报告抽 20 个随机交易日，比较「从 as_of−400 起回放」和「全历史回放」在当天的输出，报告不一致的比例。
    超过 5% 时停下，交用户决定是否延长回放窗口。
- 测试：在 200 条随机路径上比较两种起点，断言当天的输出在窗口足够长时一致；并测试初始状态需要重新武装。

### 3.7 测试

每条规则至少一条合成路径：

- setup 的创建（含没有 T 的情况）、冻结、K 出现、PL2 ≤ PL 作废、三种作废、触发后被拒也消耗 setup；
- 两种触发，以及「持续站在 K 之上不会重复触发」；
- `chased`、`gap_skip`、入场价 ≤ S；
- 每种出场；`open` / `truncated`；去重；
- 分拆屏蔽与强制离场；ETF 豁免；信号 ETF 缺 bar；
- 未来打乱；起点平移；
- **新路径的冒烟测试**：fixture → Parquet → DuckDB → 结构层 → `daily_loop` → JSON。

### 3.8 对照回测

CLI `backtest signals --strategy trend_pullback|buy_the_dip --exits common|native --basket A|B --start --end`，有集成测试。

| 运行 | 标的 | 区间 | 出场 |
|---|---|---|---|
| 主对照 A | 篮子 A + 指数 ETF 和板块 ETF | 2010-03 至 2026-12 | 两个策略都用 `common` |
| 主对照 B | 篮子 B + 同样的 ETF | 同上 | 同上 |
| 原生 | A、B 分别跑 | 同上 | `trend_pullback` 用 `native` |

输出：信号数、每年信号数、出现信号的交易日占比、胜率、平均 R、R 分布、离场原因、前瞻收益、`chased` / `gap_skip` 次数，
并按板块分别列出。报告写入 `data/reports/signals/<run_id>/`。

### 检查点 3（决策点）

**建议判据**：在主对照 A **和** B 上都满足——`trend_pullback` 的信号数 ≥ buy-the-dip 的 3 倍（两者都已去重），
平均 R（`common` 口径）> 0，且不低于 buy-the-dip 减 0.1；按板块看，结果不只靠半导体和科技。
贴：表格、信号最多和最少的 5 个月、冒烟测试结果。**用户决定**是否进入 Phase 4。

---

## Phase 4：`trend_pullback` 接入每日扫描

- 每日工作台和 digest：用 `trend_pullback` 候选替换 buy-the-dip 的主列表；buy-the-dip 保留一行计数，作为对照。
  工作台注明「排序模型未覆盖新候选」。
- 关键价格门：交易标的**及其信号 ETF** 在 as_of 当天缺失或 stale → 该标的 `BLOCKED`；QQQ / SPY 缺失 → 整个扫描 `BLOCKED`。
- 冒烟测试：fixture → Parquet → DuckDB → 结构层 → `daily_loop` → JSON → 工作台。更新 `docs/daily-runbook.zh.md`。

### 检查点 4

贴：最近交易日的扫描 JSON 摘要、工作台的变化、测试结果。

---

## Phase 5：财报事件与 `panic_reentry`

### Task 5.1 SEC 财报事件

文件：`ingestion/base.py`（`ProviderCompanyEvent` 加 `items: tuple[str, ...] = ()`）、`ingestion/sec.py`、`ingestion/news.py`、测试、`tests/fixtures/sec/`。

- 不改存储 schema：含 Item 2.02 的 8-K 写 `event_type = EARNINGS`，`quality_flags` 加 `sec_item_2.02`。
  `available_at` 取 SEC 的受理时间，这是真实的历史时间戳，不需要 `historical_backfill` 标记。
- 旧分页：由 `news.py` 逐页调用，**每页一次 `event_guard.call`**。更新 SEC 适配器的 `source_version`。
  fixture 中包含一条已知的 MU 盘后财报 8-K，用来验证时区解析。
- **CIK 映射**：下载一次 SEC `company_tickers.json`（只调用一次，经过 SEC guard），写入 raw Parquet `raw/reference_cik`，
  带全套元数据（source、source_version、fetched_at、available_at、ingestion_run_id、is_stale、quality_flags）。
  映射不到的标的列出。
- 执行：
  - `backtest_core.yaml` 的个股回填 2010 至今的 8-K，按预算分天执行。
  - 抽 MU、NVDA、JPM、XOM 各与 4 个 IR 财报日比对。
  - 列出「Item 2.02 但不是季度财报」的事件，以及每年少于 4 次的个股，交用户确认。

### Task 5.2 财报避让 `earnings_blackout`（回测和扫描共用）

文件：`storage/events.py`、测试。单位一律为**交易日**。

- **反应日 E**：由 `accepted_at` 换算成纽约时间判断。开盘前 → 当天；≥ 16:00 → 下一个交易日；盘中 → 当天；非交易日 → 下一个交易日。
- **`earnings_blackout(symbol, fill_session, cutoff_utc)`**：只使用 `available_at ≤ cutoff` 的记录。
  1. 用最近一次已发生的 E_last 估计 `E_est = E_last + 63`。窗口从 `E_est − 3 − tol` 开始（tol 默认 5）。
  2. 窗口开始后**一直保持打开**，直到出现新的 E（窗口在 E 当天结束）或到达硬上限 `E_est + 20`。
     到达上限仍没有新的 E 时，`E_est += 63`，进入下一个周期。这样迟到的财报也受保护。
  3. 没有任何历史 E 的个股 → `earnings_unknown`：信号照出，但标为 `needs_earnings_date`，不可执行。
  4. ETF 豁免。
- 人工录入的下一次财报日期（Phase 6）存在时优先使用，窗口为 [E − 3, E]。回测中没有人工录入。
- **[偏离]** 规格直接使用 8-K 日期，会泄漏未来；这里改用估计窗口。
- 测试：盘前、盘后、盘中、恰好 16:00、周末受理；估计窗口；**迟到 10 天的财报仍被屏蔽**；**到达上限后滚动，仍然受保护**；`earnings_unknown`；ETF 豁免；可得时间过滤。

### Task 5.3 `panic_reentry` 状态机（只出信号）

文件：`strategy/panic_reentry.py`、`configs/strategy/panic_reentry.yaml`、配置模型、测试。接入 `daily_loop`。

**两层状态：**

1. **信号层**：纯函数，只依赖「信号 ETF + `^VIX`」，与任何交易标的无关。
   - IDLE → ALERT：`panic(t)` 为真（规格条件 A 或 B）。
   - ALERT 期间：`B_sig` = ALERT 以来信号 ETF 的最低 low。`close_sig ≥ B_sig + 2 × atr14_sig` → ARMED，`B_sig` 在此冻结。
     **[偏离]** 规格让 B 一直更新到首批成交，这里改为在 ARMED 时冻结，使信号层与交易无关。
   - ARMED → 结束：`close_sig < B_sig`（信号层结构失败），或从 ALERT 起满 `entry_window` = 60 个交易日。
     ALERT 满 `alert_timeout` = 40 个交易日仍未 ARMED → 结束。
   - 结束后需要「重新武装」：panic 条件先变为不成立至少 1 天、再重新成立，才进入新的 ALERT。
   - 路由只读信号层：信号层处于 ALERT 或 ARMED 即为「恐慌窗口」。
2. **交易标的层**：每个标的独立，只依赖自身价格与信号层。
   - `B_sym` = ALERT 以来该标的的最低 low，持续更新到该标的首批成交，之后冻结。
   - P、Z、H1、H0 以 `B_sym` 日为锚，随 `B_sym` 一起更新。首批成交前 `B_sym` 创新低时，P、Z、H1、H0 全部按新锚重算，
     「已消耗的上穿」清零。信号层不受影响。
   - 首批成交时，把当时冻结的 `B_sig` 拷贝到该标的的持仓状态，记为 `B_sig_pos`。
     出场规则只读这份拷贝，不受同一 ETF 后续回合的新 `B_sig` 影响。
   - 新的入场只在信号层 ARMED 期间发生。已成交的持仓在信号层结束后，仍按自己的出场规则继续。

**批次表**（触发都只认上穿或首次成立当天）：

| 批次 | 触发 | 比例 |
|---|---|---|
| 1 | hold（规格指标 7）：low ≤ Z 上沿；close ≥ Z 下沿且 > `B_sym`；下影线 ≥ 50% 振幅或收阳 | 30%；若第 2 批已由 breakout 成交、第 1 批尚未成交，则为 20%，且 P = `H1_broken` |
| 2 | breakout：`close_t > H1_t`、`close_{t−1} ≤ H1_t`、volume ≥ 1.2 × `vol_ma20`；或 higher_low（含确认日起 5 日内） | 30% |
| 3 | trend：`close_t > H0`、`close_{t−1} ≤ H0`，且 `close > ma50`、`ma20_slope5 > 0` | 40% |

- **H1** = `B_sym` 日之后最近一个已确认的摆动高点。t 日用同一个 `H1_t` 同时判断 t−1 和 t。第 2 批由 breakout 触发时冻结为 `H1_broken`。
- **P**：breakout 路径下 P = `H1_broken`，否则 P = `B_sym` 日之后最近一个已确认的摆动低点；都没有则不判断 hold。**[偏离]**
- **H0** = `[B_sym 日 − 30, B_sym 日)` 内已确认摆动高点的最大值；没有则取窗口内最高 high。
- **作废条件**：财报窗口内（Task 5.2）、入场价 ≤ S、`(close − S) / atr14 > 4`。作废的触发也算已消耗该次上穿。
- **止损 S**：
  - 首批是第 1 批：S = Z 下沿 − 0.5 × atr14；
  - 首批是第 2/3 批：S = `B_sym` 日之后最近确认摆动低点 − 0.5 × atr14，没有则 S = `B_sym` − 0.5 × atr14；
  - 第 2 批成交后，S = max(S, 最近确认摆动低点 − 0.5 × atr14)。S 只升不降。
- **出场优先级**（每天只执行最高的一条）：
  1. 结构失败：`close_sig < B_sig_pos` 或 `close_sym < B_sym`（两者都在首批之后才适用）→ 全部离场；
  2. `close < S` → 全部离场；
  3. 跟踪止盈：第 3 批成交后，`close < 首批以来最高收盘 − 3 × atr14`；
  4. 部分止盈：加权浮盈 ≥ 2 × Σ risk_i → 每个已成交批次各减 1/3，每回合一次；
  5. stall：第 1 批成交后 20 日内无第 2 批 → 全部离场。**[偏离]** 只对该标的，因为各标的独立回放；
  6. 首批后满 252 日 → 全部离场。**[偏离]**
- **收益与 R**：`ret = Σ_i w_i × Σ_j f_ij × (exit_j / fill_i − 1) − 成本`，`risk_i = w_i × (fill_i − S_at_fill_i) / fill_i`，R = ret / Σ risk_i。
- **每日顺序**：开盘成交 → 出场 → 信号层更新 → 交易标的层更新 → 入场。同一天既有出场又有入场时，只执行出场。
- **分批比例对照**：30/30/40（规格）、0/50/50（纯右侧）、100/0/0。

**测试：**

- 信号层与交易标的集合无关：同一 ETF 下，增减交易标的不改变信号层输出。
- ARMED 之后个股自身创新低：锚点重算、已消耗的上穿清零。
- 旧持仓在 ETF 再次武装后，仍按自己的 `B_sig_pos` 判断结构失败。
- 每条规则至少一条合成路径。
- 终止性：随机 500 条价格路径，持仓在 252 + 20 日内全部离场。
- S 上移超过成本时，部分止盈不会被误触发。
- 重新武装；t 日之后才可得的事件不影响 t；未来打乱。
- 新路径的冒烟测试（fixture → … → JSON）。

### Task 5.4 回测

CLI `backtest panic-reentry --basket A|B --start --end`，有集成测试。

- 区间 2010-03 至 2026-12；标的为篮子 A、B 加 SOXX、QQQ 和板块 ETF。A、B 分开报告，并按板块列出。
- 内容：回合表（每个交易标的一行：触发日、B、各批成交日与价格、离场原因、收益、R）；胜率、平均 R、离场原因占比；
  panic B 单独触发的次数。
- 对照：① 买入持有；② VIX > 30 当日买入、持有 252 天；③ 100/0/0。

### 检查点 5（决策点）

**建议判据**：在 A 和 B 上，默认分批的平均 R 都 > 0；最差单笔 ≤ −1.5R；2022 年合计 R ≥ −3。
贴：回合表、对照表、三组分批比例的比较，以及 2011-08、2015-08、2018Q4、2020-03、2022、2024-08、2025-04、2026-11 的逐个说明；
冒烟测试结果。**用户决定**默认分批比例，以及是否进入 Phase 6。

---

## Phase 6：路由与恐慌扫描

- `daily_loop` 接入完整路由：
  - 信号层处于恐慌窗口 → 新入场走 `panic_reentry`；
  - 否则 regime 为 GREEN / YELLOW → 新入场走 `trend_pullback`；
  - 否则不出新信号。
  已开的信号按各自规则走完；在它离场之前，该标的不接受另一种策略的新入场。
- **组合回测**：`backtest signals --strategy routed --basket A|B`。另报告「RED 且无恐慌」的天数，以及这些时段内标的的涨跌。
- **人工录入财报日期**：`data add-earnings-date --symbol --reaction-date --timing amc|bmo --source-url`，
  以 append-only 方式写入 `raw/earnings_schedule`，带全套元数据，`available_at` = 录入时刻。
- **扫描 JSON**：模式、状态、价位、今日触发、t+1 最早下单时间、财报窗口、`needs_earnings_date`、数据门；
  标注 `simulated_state: true`，说明是模拟回放的状态，不是真实持仓。
- **测试**：路由三分支；已开信号的交接；没有 theme 的标的回落到 `default`；冒烟测试（fixture → … → 路由 → JSON → 工作台）。
- **文档**：`docs/daily-runbook.zh.md`；`docs/data-contracts.md`
  （`historical_backfill`、`reference_cik`、`earnings_schedule`、价格源和 SEC 的 `source_version` 变更）。

### 检查点 6

贴：组合回测摘要；「RED 且无恐慌」时段的报告；最近交易日的扫描 JSON；测试结果。

---

## Phase 7：敏感性、按时期报告、FOMC

- **单参数敏感性**：
  - `trend_pullback`：`pb_min`、`pb_max`、`top_lookback`、`setup_window`、`pivot_l`、`max_entry_atr`、`trail_atr`、`max_hold`。
  - `panic_reentry`：规格网格，加财报容差 tol ∈ {3, 5, 8}。
  - 价位表（若检查点 2b 通过）：价位规格的参数网格，加均线组合 20/50/200 与 20/60/250 的对比。只报告敏感性，不用于挑选参数。
- **按时期的描述性报告**（2010–2015、2016–2020、2021–2026），两个策略都做；结果不用于选参。
- **「错过」统计**；对照 ④：持有期回撤 > 25% 即卖出。
- **FOMC（可选，用户确认后再做）**：
  - 从 federalreserve.gov 抓取决议日，写入 raw Parquet，带全套元数据，并在 `configs/sources/` 中配置限流与预算；
  - 窗口为 {D−1, D}，D 不是交易日时取下一个交易日；
  - 回测加入对照 ⑤（有 / 无 FOMC 窗口）。

### 检查点 7

贴：敏感性表、按时期报告、冒烟测试结果。

---

## 已知限制

- 篮子 A 有幸存者偏差，篮子 B 有反向偏差，两者都是近似。恐慌回合约 10–20 个。
- `trend_pullback` v1 不避开财报和 FOMC；`panic_reentry` v1 只避开财报（估计窗口），不避开 FOMC。
- 财报估计窗口比真实窗口宽，`panic_reentry` 的入场机会会被低估。
- 分拆清单可能不全，依赖 Task 1.2 的大幅波动核对。
- 回填数据的 `available_at_utc` 是推断值；Yahoo 的复权会用到抓取当日的信息。
- 不模拟资金：信号间的资金竞争、同时持仓数、组合回撤都没有评估。
- 切换主候选后，ML 排序暂时不覆盖新候选。
