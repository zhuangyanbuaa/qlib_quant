# 大盘技术分：QQQ 不再跟自己比

状态：已完成。Sonnet 审查 4 条意见（SPY 缺当天、调用处没测试、特点和措辞）已全部采纳。用户 2026-12-26 要求修复。

## 问题

`_symbol_metrics` 让每个代码都减去 QQQ 的涨幅，QQQ 自己的 `relative_return_*` 恒为 0。技术分里：
"跑赢基准"的 1 分永远拿不到；趋势状态需要 `relative_20d > 0`，永远到不了 `CONFIRMED_REVERSAL`（3 分，
否则最多 2 分）。大盘技术分是 SPY、QQQ 各半，所以 QQQ 领先时大盘分偏低。
反方向也有：QQQ 落后 SPY 超过 2% 且 RSI < 45 时，不再算"尝试反转"，分数会比原来低。

## 做法

1. `compute_symbol_states` / `_symbol_metrics` 加可选参数 `self_benchmark_symbol`：只用来算基准自己的相对涨幅。
   默认 `None`，结果与现在完全一样。
2. 只有技术分的两个入口传 `SPY`：日报 `load_digest_states` 和回看 `daily_scan`，两边口径一致。
3. SPY 没有数据，或最新一天与 QQQ 不是同一天时，QQQ 记为数据不足，不给 0 分。大盘总分本来就要求两者都有。
4. `score_version` 改为 `technical-repair-v2`；文档写明新旧分数不能直接比较。

## 新分数的特点

SPY 跟 QQQ 比、QQQ 跟 SPY 比，除非打平，每天正好一个拿到相对强弱分，也最多一个是 `CONFIRMED_REVERSAL`。
所以这部分只说明谁领先，不说明大盘多强，大盘总分到不了满分。要改这一点得换算法，另行决定。

## 不改

- `run_hierarchy_diagnostics_workflow` 不传新参数。它的 QQQ 状态进入 `_sector_confirmation_gate`
  （很多 AI 股票的 `benchmark_etf` 是 QQQ）和策略校准，改了会改变买入资格，属于策略变更。
  因此看板"层级"里的 QQQ 反转分仍是旧口径。
- 已生成的日报不重写。

## 验收

- 测试：QQQ 跑赢 / 跑输 SPY 时加分 / 不加分；SPY 缺失时 QQQ 不可用；默认参数下结果不变；其他代码不受影响。
- 真实数据对比前后分数；全量测试和 `ruff check` 通过。
