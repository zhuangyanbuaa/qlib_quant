# 恐慌扫描：统一拆股价格口径

状态：已完成（2026-12-26），计划和代码审查均通过。登记在 `docs/ROADMAP.md` 的计划清单。

## 问题

`run_panic_scan` 经 `load_feature_history(critical_gap_policy="block_historical")` 读数据，每一行用的是
当日可见的版本。SOXX 2026-11-05 做 1 拆 3，10-28 的行仍是 523.93（正确约 174.4），11-03 起是拆股后价格。
`replay_panic` 跨行比较价格，于是 H0 = 523.93，第 3 批不可能触发；拆股落在持仓期内还会造成假止损。
快照路径只有一个版本，不受影响。

## 做法

1. `backtest/workflow.py::load_feature_history`，只改 `block_historical`（唯一调用方是恐慌扫描）：
   - 照旧算逐日可见的特征 `pit`，`critical_gap_sessions` / `require_critical_prices` / `price_quality_pass`
     继续用它判断。晚到的数据仍算缺口，门槛不放松。
   - 另取截止时间内每个 (symbol, session) 最新版本（排序同 `build_point_in_time_features`：
     `fetched_at_utc`, `filename`），用 `build_technical_features` 算一遍；只保留 `pit` 里有的
     (symbol, session)，数值和来源字段取最新版本，`data_cutoff_utc` 用扫描的截止时间。
   - 每行 `price_quality_pass` = `pit` 通过且最新版本也通过；`critical_prices_available` 沿用 `pit`，
     缺口日仍为 False；若关键标的最新版本不合格，该日同样为 False 并列入缺口；是 `end` 当日则抛 `PriceDataBlocked`。
   - 截止时间之后才可见的版本不得读入（查询已按 `available_at_utc <= cutoff` 过滤）。
   - 其他 policy 和快照路径的输出逐位不变。
2. `decision/panic_scan.py::scan_panic`：最新版本自身仍可能混口径（刚拆股、历史还没重抓）。
   用现有 `split_basis_mismatches(..., lookback_sessions=min(500, len(sessions)), as_of=as_of)`
   （`sessions` 是 `scan_panic` 已有的 history_start..as_of 列表，避免早期 `as_of` 超出日历；500 = 含持仓的回放影响范围，
   见 `FULL_HISTORY_START` 注释；不能用 65，否则重抓一直失败时第 66 日起会悄悄恢复错误价位）。
   - 传入前先把 `max(k, 1/k) < 1.5` 的 `split_factor` 当作 1：这类小比例（分拆、特别分配，如 0.95、1.06、1.23）
     和普通日涨跌分不开，会误报。只在扫描里过滤，**不改共用函数**，抓取和持仓风险的行为不变。
     代码里用 `shortcut:` 注明：小比例的混口径查不出来。
   - 交易标的、信号 ETF 命中就 `BLOCKED`，原因 `split_basis_mismatch:<symbol>:<date>`；
     QQQ / SPY 命中则整个扫描 `BLOCKED`。特征里没有 `split_factor` 列时跳过（单元测试的简化帧）。
   - 预期行为：修订版本的 `available_at_utc` 是抓取时间，晚于拆股日的截止时间，所以拆股当日该标的 `BLOCKED`，
     下一交易日重抓的数据可见后恢复。
3. `docs/data-contracts.md` 的 Panic re-entry scan 一节写明以上口径和新原因；并说明这份特征的修订行 `available_at_utc` 晚于原交易日，
   缺口必须取 `attrs["blocked_critical_sessions"]`，不能从帧里重算（`load_feature_history` 的 docstring 也写一句）。

## 不做

- 不改 raw、`daily_prices` 视图、`build_point_in_time_features`、`replay_panic`、策略参数。
- 不处理 ≤2% 的分红接缝（已知遗留）。不重写已生成的 `panic_scan.json`；下次扫描自然更正。

- 其他默认 policy 的调用方（持仓、杠杆、盘前、CLI）没有检查，不在本计划内。

## 测试（集成测试走 raw Parquet → DuckDB → 特征 → 扫描 → JSON）

- 拆股夹具：旧版本是拆股前价格，拆股后写入修订版本（`available_at_utc` 晚于原交易日）。
  扫描的 H0 / B_sym 等于全程单一口径数据的结果；修复前该测试必须失败。
- `as_of` 早于修订可见时间（拆股当日）：不使用修订版本，该标的 `BLOCKED`。
- 关键标的某日原本缺失、后来补上：仍列入 `blocked_critical_sessions`。
- 最新版本仍混口径：标的 `BLOCKED`；QQQ 混口径：整个扫描 `BLOCKED`；拆股早于 `as_of` 超过 65 个交易日时仍 `BLOCKED`。
- `split_factor` 为 1.057 或 0.9535 的平稳序列不误报。
- 没有修订时，`block_historical` 与快照路径结果相同（已有测试继续通过）。

## 验收

- 全部测试和 `ruff check` 通过；不运行 `ruff format`。
- 真实数据 `as_of=2026-12-23`：SOXX 的 H0 约 174.6，其余价位与快照结果相差不超过 1%。
- 不碰工作区里他人未提交的文件；不提交。
