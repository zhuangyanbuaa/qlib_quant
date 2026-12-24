# 审计必修项 1–5

来源：2026-12-24 全仓库审计，用户选定先修 1–5。状态：Sonnet 审查一次（5 条意见，全部采纳），已完成，未提交。

## 目标

持仓检查、风险底稿和日报不再因为录入错误、旧止损、拆股、旧数据标记而停掉或给出错误的卖出提示。

## 已核实的事实

- `record_manual_fill` 只有 `cli.py` 的 `journal add-fill` 在正式代码里调用；测试直接调用它。
- `storage` 层不应依赖 `decision` 层，所以校验放在 CLI，不放进 `sqlite.py`。
- 用户现有 12 笔成交，已全部平仓，都没填止损。MUU 在 2026-07-15 有 20 倍拆股；买入日期写 07-02、价格 38.91，
  但记录是 11-23 补录的，已经是拆股后的口径（当天复权收盘约 37）。**所以不能自动调整股数**，否则 1100 股会变成 22000 股。
- `is_stale` 的行共 89,015 行、75 只，全部带 `stale_at_migration` 标记。它表示"迁移时整个文件较旧"，不表示那根 K 线有错。
- 75 只中 42 只仍在更新，全部在配置里，抽查的 6 只都从 04-29 直接接到 04-30，没有断档；33 只已停更，
  其中只有 QS（最后 2026-10-09，原始候选名单）还是配置里的成员。
- 模拟盘的买入时间固定等于开盘时间，所以第 5 条的规则不影响它。

## 改动

### 1. 拒绝会弄坏记录的成交（`src/quant_system/cli.py`，`journal_add_fill`）

写入前，把新成交（含 `created_at_utc`）和同一股票的 `store.manual_fills(symbol=symbol)` 合在一起交给 `reconstruct_open_positions` 试算。
抛 `ValueError` 时转成 `typer.BadParameter`，不写入，退出码非 0，信息里保留原因。
按成交时间排序试算，所以"补录一笔早于买入的卖出"也会被拒绝；补录缺失的买入仍然可以。

### 2. 清仓后再买，不沿用旧计划（`src/quant_system/decision/journal.py`）

BUY 分支里，持仓数量为 0 时同时把 `signal_id`、`stop_price`、`target_price` 设为 `None`。
加仓（数量不为 0）的行为不变。

### 3. 记录之后发生拆股：停下来提示，不自动换算

- `OpenPosition` 末尾增加 `first_recorded_at_utc: datetime | None = None`：本轮持仓（从 0 开始）所有 BUY 的最早
  `created_at_utc`。`to_dict` 要转成 ISO 字符串或 `None`。
- `journal.py` 增加 `split_since_recorded(position, prices, *, as_of) -> date | None`：找出该股票
  `split_factor != 1` 且 `记录日（纽约日期） < session_date_ny <= as_of` 的最早一天；`first_recorded_at_utc` 为空时用 `entry_time_utc`。
- `positions.py`：`run_position_check_workflow` 从 `min(as_of, 最早记录日的纽约日期)` 读行情（记录日可能晚于 `as_of`，
  不取较小值会读不到数据而报错）。截止仍是 `as_of`，判断仍只用 `as_of` 当天的 K 线；找拆股要用质量过滤之前的行。
  把命中的日期传给 `evaluate_position(..., split_session=None)`。命中时返回与"缺行情"相同形状的结果：
  `recommended_action="REVIEW_MISSING_PLAN"`，`primary_reason="split_since_recorded:<日期>"`，不输出按新价格算出的盈亏。
- `portfolio_risk.py`：命中时加入阻断原因 `split_since_recorded:<代码>:<日期>`，沿用现有的 `BLOCKED` 流程。
  行情读取起点取"现有起点"和"最早记录日"中较早的一个。
- 模拟盘不改：它没有修正成交的命令，且目前没有任何模拟成交。
- 文档：`docs/daily-runbook.zh.md`、`docs/daily-runbook.md`、`docs/daily-workbench.md` 写明处理办法：
  用原数量按原成本价录一笔 SELL，再用新数量、新价格录一笔 BUY，先录 SELL。成交时间都写拆股日的开盘时间
  （不能写盘中，否则第 5 条会把它当成当天买入）。BUY 要重新填 `--stop-price`、`--target-price`、`--signal-id`。
  同时写明：持有天数会从拆股日重新算，周报会把这两笔算进成交数。

已知限制：在拆股当天或之后才补录、却仍填旧股数的成交，不会被发现；迁移来的旧行情没有拆股记录。

### 4. 迁移时的"过期"标记不再当成坏数据（`src/quant_system/quality/prices.py`）

`price_quality_mask` 中，`is_stale` 为真但 `quality_flags` 含 `stale_at_migration` 的行，不再因 `is_stale` 被排除；
其他检查照常。没有 `quality_flags` 列、标记为空或缺失时，行为与现在相同。
原始 Parquet 不改，`is_stale` 和标记都保留。同步更新 `docs/data-contracts.md`。

不采用"补写确认行"：新行的可用时间是现在，历史回测按截止时间看不到它们，修不好回测。

### 5. 盘中买入的当天只用收盘价判断（`src/quant_system/decision/positions.py`）

`evaluate_position` 中，若 `entry_time_utc` 的纽约日期等于 `as_of`，且晚于当天开盘时间，则用收盘价代替当天的开高低。
若全天最低价碰到止损、但收盘价没有，其他规则照常判断；只有最终仍为 `HOLD` 时，才把 `primary_reason` 设为
`"stop_touched_on_entry_day_unverified"`，
因为日线无法判断是买入前还是买入后碰到的。开盘时或开盘前的成交、买入日之后的日子，行为不变。

已知限制：老仓位当天加仓并改了止损的情况不处理。

## 测试（每条都要先在旧代码上失败）

1. CLI：卖出超过持仓、卖出早于买入，都退出非 0 且 `fills_manual` 行数不变；正常买卖仍成功；
   另一只股票的坏记录不影响本次录入。
2. 清仓再买：不填止损时三个字段都为 `None`；填了用新的；加仓仍保留旧止损。
3. 拆股：记录早于拆股 → 持仓检查为 REVIEW、风险底稿为 BLOCKED；拆股后补录（MUU 的情形）→ 不拦；
   按文档录 SELL + BUY 后 → 恢复正常；`as_of` 早于拆股日 → 不拦；
   记录日晚于 `as_of` → 持仓检查正常完成。
4. 质量检查：带 `stale_at_migration` 的行通过；普通 `is_stale` 行仍被拒；带标记但价格无效的行仍被拒。
5. 买入当天：15:55 买入、早盘低点破止损 → 不是 EXIT_STOP；收盘低于止损 → EXIT_STOP；开盘成交 → 仍用全天区间；次日 → 仍用全天区间；
   RED 市场且早盘破止损、收盘未破 → DEFENSIVE_ROTATION。

## 验收

- 新测试全过，全量 `uv run python -m pytest` 和 `uv run ruff check` 通过（不运行 `ruff format`）。
- 用真实数据只读核对：2025-10-28 至 2026-04-29，那 75 只的买入信号从 0 变为大于 0。
- 不改 `data/`、`.env`；不提交、不推送；不动本次范围外的未提交改动。

## 对回测的影响

第 4 条会改变所有用到这 75 只股票的历史回测结果，旧报告与新结果不可直接比较。策略参数和冻结的研究快照不变。
