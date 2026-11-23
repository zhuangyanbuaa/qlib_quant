# 持仓风险底稿 + 每日简报 实施计划（v2，已合并交叉审查）

> 按任务逐个执行。每个 Phase 末尾是检查点：停下，贴证据，等用户确认后再继续。
> 不提交、不推送、不调策略参数、不扩大范围。联网抓数前先问用户。

**目标：** 把 repo 的日常用途从“找买点”转为“持仓风险监控 + 事实底稿”。数字由 repo 产出（确定、可复现），
Claude 在底稿之上写每日简报（新闻、宏观、基本面，必须带来源）。

**背景（2026-11-22 已在本地数据上验证）：**

- 近期拆股：CTVA（2026-10-01，split_factor 6.665）、SOXX（2026-11-05，3:1）、SNDK（2026-11-20，8）。
- SOXX：11/02 及以前的最新版本是旧口径（约 450），11/03 起是新口径（约 150）。
  Yahoo 调整历史有滞后：11/06 抓取时 11/03 仍为 465，11/07 抓取时才变成 155。
- 重抓重叠交易日时，`available_at_utc` 仍标成交易日收盘时间（`src/quant_system/ingestion/prices.py:167`），修订被回溯。
- 本地 raw 共有 1635 个 symbol，其中 257 个在 11 月有更新。
- `fills_manual` 为空：实际持仓不在系统里。

**本计划不做：** buy-the-dip / ML / rotation 改动；股息复权接缝修复；premarket / daily-scan 的 live cutoff 改造（见已知限制）；
Telegram / launchd；预测打分；`manual_research` 改造；改存未复权价格。

---

## Phase 1：价格口径修复

### Task 1.1 拆股口径连续性检查（纯本地，不联网）

文件：`src/quant_system/quality/prices.py`，`tests/unit/` 下对应测试。

新增 `split_basis_mismatches(latest: pd.DataFrame, lookback_sessions: int = 30) -> dict[str, date]`：

- 输入：每个 (symbol, session) 的最新版本。
- 规则：最近 `lookback_sessions` 个交易日内，若某 bar 的 `split_factor = k != 1`（拆股日 s），
  检查 s 及其之前 `lookback_sessions` 个交易日内**任意相邻两天**：只要有一对的 前一日 close / 后一日 close
  落在 k 的 ±20% 内，就返回 `{symbol: s}`。
  原因：重叠窗口的重抓会把拆股日前几天先调整好，新旧口径的接缝会前移到拆股日之前
  （实测：SOXX 接缝在 10-30 → 11-03，拆股日是 11-05；SNDK 接缝在 11-04，拆股日是 11-20）。
- 已调整好的历史拆股（窗口内没有约等于 k 的跳变）不会命中。这样就不会因为 CRWD、MNST、XL* 等的旧拆股而重复重抓。
- 注释：`shortcut: 若拆股后 30 个交易日内恰有一次约等于 k 的真实单日涨跌会误报，窗口过期后自动消失`。

测试：

- 未调整的 3:1 拆股命中（接缝在拆股日当天）。
- 接缝在拆股日之前 3 个交易日（模拟重叠重抓已调整近端几天）也命中。
- 已调整的拆股不命中。
- 超出 lookback 的拆股不命中。
- 正常的大幅波动（无 split_factor）不命中。

### Task 1.2 写入规则与自愈重抓

文件：`src/quant_system/ingestion/prices.py`，`src/quant_system/cli.py`（`data update-prices`），
`tests/integration/test_price_update_service.py`，`docs/data-ingestion.md`。

写入规则（对本次抓到的每个 bar，与该 (symbol, session) 已存最新版本比较）：

| 情况 | 动作 |
| --- | --- |
| 无已存版本 | 照旧写入，`available_at_utc` = 该交易日可得时间 |
| OHLC 最大相对差 ≤ 2% | 不写（不记 warning，否则几乎每次正常 run 都会变成 DEGRADED） |
| > 2% | 写新版本，`available_at_utc = started_at`，`quality_flags` 加 `provider_revision` |

2% 是模块常量（不进配置）。它高于常见的季度股息复权，远低于任何拆股。
注释：`shortcut: 股息复权接缝不修，若需要精确总回报再改存未复权价格`。

自愈重抓：

- 每次 run 写完增量后，对本次请求的 symbol 跑 `split_basis_mismatches`。
- 命中的 symbol 按 `start` = 其已存最早交易日**分组成批**，经同一个 `ProviderGuard` 整段重抓，按上表写入。
- 重抓失败或超预算，只记入 `warnings[symbol] = "split_refresh_pending"`，**不进 `failed`**，
  因此不触发 `core_symbol_failed` 或 `failure_fraction_exceeded`。
- 下一次 run 的检查仍会命中，所以会自动再试。这能解决“失败后永久混合口径”和“Yahoo 调整滞后超出重叠窗口”两个问题。
- 不新增 `PriceUpdateReport` 字段；全部通过现有的 `warnings` 表达；有 warning 的 run 状态为 `DEGRADED`（现有逻辑）。
- 新增 `--full-refresh` 选项：对选中的 symbol 跳过“已是最新”判断，整段抓取，同样按上表只写差异。
  `service.run` 加 `full_refresh: bool = False` 参数；`operations/pipeline.py` 的现有调用不变（默认 False）。
- Yahoo adapter 本身不改，`source_version` 不变；修订通过 `provider_revision` 标记和 `available_at_utc` 区分。

测试（固定 fixture + 假 provider）：

1. 重叠行相同 → 不写。
2. 重叠行差 0.5% → 不写，状态仍为 `SUCCESS`。
   现有的 `test_incremental_update_uses_overlap_and_advances_latest_session`（101.0 → 101.5）
   应改为 `rows_written == 1`，并在测试中注明原因。
3. 重叠行差 > 2% → 写修订，`available_at_utc = started_at`。
4. 已存未调整拆股（Task 1.1 命中）→ 整段重抓，修订后最新版本口径连续。
5. 整段重抓时 provider 仍返回旧口径（Yahoo 滞后）→ `split_refresh_pending`；下一次 run 再试并修好。
6. 重抓超预算 → warning，状态不是 `BLOCKED`，即使是核心 symbol。
7. 新交易日首次写入的 `available_at_utc` 不变（现有测试保持）。
8. `--full-refresh` 的 CLI 测试一条。

运行：
`.venv/bin/python -m pytest tests/integration/test_price_update_service.py tests/integration/test_price_decision_cutoff.py tests/unit/test_cli.py`

### Task 1.3 修复存量数据

1. 本地跑 `split_basis_mismatches`，覆盖全部 1635 个 symbol，列出命中名单（预计含 SOXX、可能含 CTVA、SNDK），贴给用户。
2. **用户确认后**只对命中名单联网：`uv run quant data update-prices --symbols <名单> --full-refresh`。
3. 验证：
   - SOXX 2026-10-30 最新版本 close ≈ 157.17（471.51 / 3）。
   - 再跑一次检查，命中为空。
   - 单日 |收益| > 40% 的列表只作为人工复核清单贴出，不作为通过条件（MUU、OKLO 等高波动品种会误报）。
4. 在 `docs/data-contracts.md` 记录已知限制：
   - 修订的 `available_at_utc` 是抓取时间，所以 2026-11-05 到修复日之间的历史回放仍看到混合口径；这是系统当时真实看到的数据。
   - premarket / daily-scan 使用交易日 cutoff，修复后要等下一个交易日的数据入库才会看到新口径（约 1 个交易日）。
     持仓风险底稿不受影响，见 Task 2.1。

### 检查点 1

贴：测试结果、命中名单、修复 run 报告、SOXX 修复前后对比、复核清单。
跑 `.venv/bin/python -m pytest -q`、`uv run ruff check .`，以及现有端到端冒烟测试 `tests/integration/test_daily_pipeline.py`。

---

## Phase 2：持仓风险底稿

### Task 2.0 用户录入（用户操作）

- 持仓：用现有命令录入，例如
  `uv run quant journal add-fill --symbol MU --side BUY --quantity 100 --price 467 --fill-time <时间>`。
- 现金：在 `.env` 加 `QUANT_PORTFOLIO_CASH=<金额>` 和 `QUANT_PORTFOLIO_CASH_AS_OF=<YYYY-MM-DD>`。
  系统会把 as-of 日期之后的 fill 自动计入现金（买入扣钱，卖出加钱，扣佣金），所以只在出入金时才需要改。
- 风险上限：用户填写 `configs/portfolio/risk_limits.yaml`。**数值由用户决定**：

```yaml
max_underlying_exposure_pct:   # 单一标的方向敞口（含杠杆换算）/ 总资产
max_leveraged_product_pct:     # 杠杆产品市值 / 总资产
max_single_position_pct:       # 单一持仓市值 / 总资产
min_cash_pct:                  # 现金 / 总资产
stress_shocks: [-0.05, -0.10, -0.15]   # 每项须在 (-1, 0) 内
leverage_overrides: {}         # 杠杆宇宙外的杠杆产品，例如 SOXL: {underlying: SOXX, multiplier: 3}
```

### Task 2.1 风险计算

文件：新增 `src/quant_system/decision/portfolio_risk.py`，`tests/unit/test_portfolio_risk.py`；
`src/quant_system/settings.py` 加 `portfolio_cash` 和 `portfolio_cash_as_of`（均为可选）。

数据口径：

- 这是**当下**风险，不是历史回放。价格读取“现在可得”的最新版本（cutoff = 运行时刻），
  输出 `data_cutoff_utc` = 运行时刻、`session` = 最近一个已完成交易日。
  所以拆股修复后当天即生效。
- 持仓：只复用 `reconstruct_open_positions(registry.manual_fills())`。
  不复用 `run_position_check_workflow`，因为它在缺价时会静默退回成本价。

阻断（`BLOCKED`，退出码 2，不输出风险结论）：

- SPY / QQQ 关键行情检查失败（现有 `require_critical_prices`）。
- 任一持仓在最近交易日没有可靠 bar，或命中 `split_basis_mismatches`。
- 现金未配置。

杠杆映射：

- 来源一：`leverage_overlay_universe.yaml` 里的 `leveraged_etf_symbol` 和 `alternative_leveraged_etfs`，
  倍数由 `product_type` 得出（`*_2x` → 2）。
- 来源二：`risk_limits.yaml` 的 `leverage_overrides`。
- 其他 symbol 按 1 倍计，并列入输出的 `assumed_1x` 清单，让人一眼看到。

输出：

- 每个持仓：quantity、close、market_value、cost_basis、unrealized_pnl / pct、weight。
- 每个 underlying：direction_exposure、占总资产比例。
- 汇总：equity、cash（含 as-of 之后 fill 的调整）、cash_pct、leveraged_product_pct。
- 压力测试：每个冲击幅度下各 underlying 的损失，以及全部同幅变动时的合计。
  单个持仓的损失以其市值为上限。注释：`shortcut: 线性一日近似、无 beta`。
- 关键价位（持仓、underlying、QQQ、SOXX）：prev_close、20 日高/低、252 日高/低、MA20/50/200。
  直接从 bar 计算，并标注“股息复权价，可能与券商图表略有差异”。
- 市场状态：QQQ regime（复用现有 annotate 路径）。
- corporate_actions：最近 10 个交易日有 `split_factor != 1` 或 `provider_revision` 的 symbol。
- violations：`[{rule, limit, actual}]`。

测试（fixture 用 2026-11-20 的手工核对数字）：

- MU 100 股 @595.64，MUU 1100 股 @9.64，APLD 500 股 @11.49，现金 20000 →
  equity = 95,913；MU 方向敞口 = 80,772（84.21%）；MU -10% 压力测试 = -8,077。
- 限额低于实际值时触发 violation，高于时不触发。
- QQQ 缺失、持仓缺价、持仓命中拆股检查、现金未配置 → 各自 `BLOCKED`。
- as-of 之后有一笔买入 → 现金相应减少。
- `leverage_overrides` 生效；未知 symbol 进 `assumed_1x`。
- -60% 冲击下，2x 产品损失不超过其市值。

### Task 2.2 CLI

- `quant portfolio risk`，无其他选项：写 `portfolio_risk.json` 和 `portfolio_risk.md` 到
  `data/reports/daily/<session>/<run_id>/`（沿用 `decision/reports.py` 的写法）；
  打印两个文件路径；`BLOCKED` 时退出码 2。
- `portfolio_risk.md` 是简报里所有数字的唯一来源（见 Phase 3）。
- 测试：`tests/unit/test_cli.py` 加一条。

### 检查点 2

用真实数据跑一次，贴输出；与 ChatGPT 11/20 报告第 3 节手算数字逐项对照。

---

## Phase 3：每日简报 skill

### Task 3.1 `.claude/skills/daily-brief/SKILL.md`

步骤：

1. `uv run quant data update-prices --symbols <持仓 + 对应 underlying + 行业 ETF + SPY,QQQ>`；
   symbol 列表来自上一份 `portfolio_risk.json`，首次运行时由用户提供。
   结果为 `BLOCKED` → 只报告阻断原因，停止。
2. `uv run quant portfolio risk`；退出码为 2 → 只报告阻断原因，停止。
3. 网络搜索：持仓的 underlying、行业 ETF、宏观（Fed、CPI/PPI、主要指数、VIX），限近 48 小时；每条附来源链接。
4. 写 `data/reports/briefs/<session>.md`：
   1. 一句话结论
   2. **原样拼接 `portfolio_risk.md`**（用 shell 拼接文件，不让 LLM 重写任何数字）
   3. 新闻、基本面、宏观（带来源）
   4. 情景分析，加 3 条可验证预测
   5. 数据冲突与不确定之处（网上数字与底稿不一致时只能写在这里）
5. 预测追加到 `data/reports/briefs/predictions.jsonl`：
   `{session, run_id, data_cutoff_utc, symbol, claim, horizon, created_at}`。

skill 内写明的硬规则：

- 不得淡化或否决 violations。
- 不给具体下单指令，只给“规则提示 + 可选动作”。
- 不写入 raw 数据。

验证：手动跑一次 `/daily-brief`；用 `grep -F` 确认简报里包含 `portfolio_risk.md` 的全文。

### 检查点 3

贴一份真实简报。运行两周后再决定：是否接 Telegram / launchd、是否写预测打分、
是否归档 `manual_research`、buy-the-dip calibration、ML 模块，以及是否做 premarket 的 live cutoff。
