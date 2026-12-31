# 审计应修项 6、7、8、10

来源：2026-12-24 全仓库审计，用户要求"多进行修复"。状态：v3，Sonnet 审查两轮（共 11 条，全部采纳），已完成，未提交。第 9 条在 `2026-12-24-watchlist-fixes.md`。
前提：`2026-12-24-audit-must-fix.md` 和自选股修复都已完成，本计划在它们之后做。

## 已核实的事实

- 持仓检查和模拟盘只看 `as_of` 当天。漏跑一天，那天碰到的止损就不会再出现。模拟盘目前没有任何成交。
- `operations.sqlite` 356 MB。`scheduled_daily_runs.result_json` 149 MB，`pipeline_runs.summary_json` 137 MB（其中 `stages` 69 MB，
  与 `pipeline_steps` 完全重复），`pipeline_steps` 69 MB。`summary["stages"]` 只被 `run_daily_pipeline` 的返回值和测试使用；
  复用旧结果时返回的是数据库里的 `summary_json`。`pipeline.json` 也有一份完整的 `stages`。
- 交易记录（`fills_manual`、`paper_fills`、`manual_decisions`）在同一个文件里，没有任何备份。
- 远端 `copilot/rotation-r0` 改了 `storage/sqlite.py`，没改 `positions.py`、`paper.py`；它也让 `record_manual_fill` 调用 `_fill_record`。

## 改动

### 6. 补查漏掉的交易日（`decision/positions.py`、`decision/paper.py`、`operations/weekly.py`）

共用函数（都在 `positions.py`）：

- `load_daily_bars(*, repository, database_path, symbols, start, end, benchmark_symbol) -> (frame, bars)`：
  `frame` 是质量过滤前的行情（给拆股检查用），`bars` 是 `dict[代码, dict[日期, K 线]]`，已去掉不合格的行。
  替换 `_load_daily_bars` 和 `paper.py` 的 `_daily_bars`。`symbols` 为空时返回空结果。
- `missed_exit(position, bars, *, since, as_of, config, actions) -> (dict | None, list[date])`：`since` 是带时区的时间。
  从 `since` 的纽约日期起，到 `as_of` 前一个交易日止，按 NYSE 交易日逐日调用现有的 `evaluate_position`
  （`feature_row=None`、`market_regime="UNKNOWN"`），返回第一个 `recommended_action` 属于 `actions` 的结果。
  不属于 `actions` 的结果跳过，继续往后查（持仓满期后每天都是 `EXIT_TIME`，不能在那里停下）。
  没有合格 K 线的交易日收进返回的列表。
  `since` 当天，把传入的 `entry_time_utc` 换成 `since`，这样开盘后才开始的只用收盘价（沿用第 5 条的规则）。

**真实持仓**（`run_position_check_workflow`）

- `OpenPosition` 末尾增加 `last_recorded_at_utc: datetime | None = None`：本轮持仓所有成交（含 SELL）最晚的 `created_at_utc`；
  `to_dict` 同样转成字符串或 `None`。`since = max(last_fill_time_utc, last_recorded_at_utc)`：
  后来才补录的止损，不能拿去判断录入之前的行情（用户现有的买入都是几个月后补录的）。
- 读取起点：`min(as_of, 最早记录日, since 的纽约日期)`。拆股检查的结果和现在相同。
- 持仓自己有 `stop_price`、没有拆股、当天结果不是 `EXIT_STOP` 时（当天缺 K 线或缺备用目标价的 `REVIEW_MISSING_PLAN` 也查），用 `actions={"EXIT_STOP"}` 补查；
  传入一份 `target_price=inf` 的副本，所以只填了止损也能查，先碰到目标价也不影响。
- 查到时，当天这一行改为 `EXIT_STOP`，`primary_reason="missed_stop:<日期>"`，预计卖出价用当天收盘价扣滑点（当天没有合格 K 线时为空）
  （过去的价格已经卖不到）。其他字段仍是当天的值。在用户记录新的成交之前，每天都会提示。
- 每行增加 `unchecked_sessions`：补查时没有合格 K 线的日期列表，没有就是空列表。
- 没填止损的持仓不补查：按 ATR 推算的止损只对 `as_of` 有效，不能拿去判断过去。文档写明。漏掉的目标价也不提示。

**模拟盘**（`run_paper_advance_workflow`）

- 最后一次成交的纽约日期晚于 `as_of` 的持仓跳过，`paper_action="SKIP"`，`primary_reason="as_of_before_last_fill"`。
  否则卖出会排在买入之前，之后每次重建持仓都会报错。
- `since = last_fill_time_utc`（模拟买入本来就可以事后补记，止损是当时定好的）。读取起点是所有持仓中最早的成交日和 `as_of` 的较小值。
- 先用 `actions={"EXIT_STOP", "EXIT_TARGET", "EXIT_TIME"}` 补查；没有才判断 `as_of` 当天。
  查到时按那一天的结果卖出，成交价、成交时间和 `fill_id` 里的日期都用那一天。
  买入和卖出的 `record_paper_fill` 都传 `created_at_utc=generated_at_utc`，周报才能按运行时间归周。
- 拆股从成交日算起（传 `first_recorded_at_utc=None` 的副本给 `split_since_recorded`），因为模拟买入可以事后补记，价格却是当时的。
  遇到拆股给 `REVIEW_MISSING_PLAN`，不补查、不卖出。
- `run_paper_update_workflow`：股票已有未平的模拟持仓时 `SKIP`，原因 `paper_position_already_open`；同一次运行里先买入的也算。
  这和回测的 `already_held` 规则一致，也避免加仓盖掉更早的止损。

**周报**：模拟成交按 `created_at_utc` 归周（`event = created`），否则周五破止损、下周一补记的卖出，两周的周报都看不到。真实成交不变。

已知限制：复权价会随后来的分红下调，过去某天的最低价可能因此略低于当时的真实值；提示里带日期，便于核对。
部分卖出之后，之前漏掉的止损视为已处理。成交之后、录入之前碰到的止损不会提示。

### 7. 模拟买入按股数算佣金（`decision/paper.py`）

`_paper_entry_row` 接收 `quantity: int = 1`（现有测试直接调用它），`commission` 乘以它，使报告行和成交记录一致。

### 8. 数据库体积和备份

- `operations/pipeline.py`：写入 `registry.finish` 时去掉 `stages`；`pipeline.json` 和函数返回值不变。
  复用旧结果时，从 `registry.stages(run_id)` 重新拼出 `stages`，和首次返回的结构相同。旧记录照常能读。
- 新增 `backup_journal(database_path, backup_dir, *, now)`（`storage/sqlite.py`）：用只读方式打开原库，把
  `fills_manual`、`paper_fills`、`manual_decisions` 三张表的结构和内容复制到 `<backup_dir>/journal-<UTC 日期>.sqlite`。
  `backup_dir` 由调用方传入，固定为 `settings.resolved_data_dir / "backups"`，不能写死仓库路径，否则测试会写进真实 `data/`。
  三张表在同一个读事务里读。
  先写临时文件再替换；缺表就跳过；同一天覆盖。文件只有几十 KB，不自动清理。
- `run_daily_pipeline` 拿到锁后调用一次；失败只记警告，不影响日报。`journal add-fill` 写入成功后也调用一次，同样只警告。
- 三张表都没有记录时不写。当天已有备份、而任一张表的行数比它少时不覆盖，只警告：主库可能已损坏或被重建。
- 文档写明恢复办法，以及备份和原文件在同一块硬盘上，防不了硬盘损坏。
- **不清理现有的 356 MB**：那要改动用户的历史数据，另外问用户。

### 10. 合并重复代码（只做有实际风险的两处）

- `record_manual_fill` 改用 `_fill_record`，删掉自己那份检查。
- 两个读行情的函数合并成 `load_daily_bars`，见第 6 条。
- 11 份 `_ensure_utc` 不动：`gates.py` 那份行为不同，其余合并要改 10 个文件，会和远端分支冲突，收益很小。

## 测试（6、7、8 都要先在旧代码上失败）

1. 真实持仓：周二破止损、周三回升，周三检查 → `EXIT_STOP`，原因带周二日期，价格按周三收盘；没漏掉 → `HOLD`。
   持有到第 8 天才破止损、第 9 天检查 → 仍能查到。先碰目标价、次日破止损 → 查到止损。只填了止损 → 能查到。
2. 只碰过目标价 → 不提示。没填止损 → 结果和以前相同。破止损后又记录了新成交 → 不再提示。
   开盘卖出一半、当天收盘破止损 → 次日提示。中间一天 K 线不合格 → 出现在 `unchecked_sessions`。
   几个月后才补录、止损高于补录前的低点 → 不提示；补录加仓并抬高止损 → 也不提示。
   以上成交都要显式传 `created_at_utc`，否则默认是现在，补查区间为空，测试会失去意义。
3. 模拟盘：周二破止损、周三才运行 → 卖出记在周二，价格按周二；连续跑两次只有一笔卖出；`as_of` 早于买入日 → 跳过，账本仍能重建；
   已有持仓时新信号 → `SKIP`。周五破止损、下周一补记 → 出现在下周的周报。
4. 模拟盘：成交后拆股、拆股后才补记买入 → 不卖出，`REVIEW_MISSING_PLAN`。
5. 买 100 股，佣金是 1 股的 100 倍，报告行与成交记录相同。
6. 每日流程：数据库里的 `summary_json` 没有 `stages`，`pipeline.json` 有；复用时返回值的 `stages` 与首次相同。
7. 备份：写在 `tmp_path` 下；三张表内容一致；空库不写；行数变少时不覆盖；备份失败时日报和录入仍成功；备份不改原库。

## 验收

- 新旧测试全过，`uv run ruff check` 通过（不运行 `ruff format`）。
- 用真实 `operations.sqlite` 的只读副本试备份：12 笔成交都在，原文件的大小和修改时间不变。
- 实作和测试不写 `data/`；不提交、不推送。
