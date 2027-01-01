# 外部审查后的 7 处修复

状态：代码已完成，已审查（用户 2027-01-01 批准"修这 7 处"）。缺陷修复，不占步骤，不改策略参数，不下单。

范围外：拆 CLI、`portfolio/` 层、Dashboard 重做、收益归因、压力测试、档位配置拆分、Yahoo 复权、SQLite WAL。

## 任务

1. **未来日期的成交。**
   - `cli.py` `journal add-fill`：`filled_at > created_at` 时 `typer.BadParameter`，不写库。
   - `decision/portfolio_risk.py`：任一 fill 的时间晚于 `now`，加阻断原因 `future_fill:代码:纽约日期`。
     买入前检查本来就把这里的阻断原因算作不通过，所以 `pretrade._brake` 不改（它的 `>=` 仍是保守的兜底）。
   - `labels.py` 加 `future_fill` 的中文。
2. **漏扫的日期不能当成没有买点。**
   - `trend_scan.log_trend_signals`：`scan["status"] == "COMPLETED"` 时，在写完买点之后，往 `signal_log` 追加完成标记：
     `signal_kind="alert"`、`event_code="scan_completed"`、`symbol="*"`，每个实际跑过的规则版本一行
     （现行规则一行；放宽规则只有真的在这次扫描里启用时才有一行）。扫描结果需要带上实际跑过的版本列表 `scanned_rule_versions`。
     没有个股能跑放宽规则（`loose_symbols` 为空）但档位允许放宽时，算跑过。BLOCKED 不写标记。同日重跑不重复。
   - `tier_forward._record`：追加新日期时，检查信号日 `[最后已存日, session)` 里每个规则版本有没有标记。
     缺的不阻断（补不回来，阻断会永远停住），而是写进这次追加各行的 `revision`，文字为
     `日期：没有扫描记录（现行/放宽），这天的买点未知，不是没有买点`，并在返回值里列出 `scan_gaps`。
     仪表盘和 CLI 已经显示 `revision` 里的每一行。
   - 标记上线前的日期无法判断：只检查不早于该策略最早一个标记（任何版本）的日期，用 `shortcut:` 注释写明。
     最早标记要查该策略的全部记录，不能复用带 `start_session` 的查询，否则新序列首日漏扫会被跳过。
   - 只按日期判断：完成的扫描里个别股票因缺价被 `dropped`，仍算扫过；用 `shortcut:` 注释写明。
   - 当天扫描失败时照常写当天净值（当天净值不依赖当天的信号），下一次追加时报告缺口；同日重跑成功就没有缺口。
3. **前向记录满 126 个交易日收益前不给建议。** `tier_forward_summary`：首行是起点，不算收益，
   所以 `sessions - 1 < 126` 时 `messages` 为空；净值、差异和 `revision_warnings` 照常。常量 `MIN_RETURN_SESSIONS = 126`。
4. **旧回测开盘仓位。** `backtest/engine.py`：删掉入场前的 `portfolio.mark(closing_prices)`；收盘后的保留。
5. **分档回测同日买入上限。** `backtest/tier_account.py` `simulate`：当天新买的按买入金额计入 `sleeve` / `loose_sleeve`，
   旧持仓仍按前一日收盘；删掉对应的 `shortcut` 注释。
6. **成交后、录入前的拆股。** `portfolio_risk.py`：对每个持仓用"按成交时间"的口径（同 `positions._from_fill`）再查一次拆股；
   只有录入后口径没有命中时，才加警告 `split_since_fill:代码:日期`，**不阻断**（按拆股后股数补录是合法的）。
   行情查询起点要覆盖成交日。
7. **现金日期过期。** `portfolio_risk.py`：`now` 的纽约日期减 `portfolio_cash_as_of` 超过 7 天，
   加警告 `cash_as_of_stale:日期`，不阻断。

6、7 共用报告新字段 `warnings: list[str]`（代码，不含金额；没有就是空列表）。显示位置：`render_markdown`、
"今日结论"页的风险说明（`daily_summary._risk_notes`，旧报告没有该字段时不显示）、买入前检查的 `notes`。`labels.py` 加中文，三处生成文字时都调用 `label()`，不直接显示代码。

## 测试（每条先确认在旧代码上失败）

- add-fill 未来时间被拒且没有写入；当前和过去时间照常。
- 日志有未来的盈利卖出时，风险报告 BLOCKED，买入前检查不通过。
- 完成的扫描写标记、BLOCKED 不写、重跑不重复；放宽标记只在启用时写。
- 前向记录：漏扫一天 → 下一次追加有缺口说明且只报告一次；没漏 → 无；上线前的日期 → 无；同日补扫 → 无。
- 125 个收益日无建议，126 个有。
- 改变入场日的收盘价，入场股数不变（已有另一持仓时也不变）。
- 同日多只高开 3% 时，按成本合计不超过 30%，放宽不超过 10%。
- 拆股在成交后录入前 → 警告不阻断；录入后 → 仍阻断。现金日期 7 天无警告，8 天有。
- 因行为改变而要更新的旧测试：`test_trend_scan_smoke.py` 的 `signals()` 断言只看 `entry`（另加标记断言）；
  `test_pretrade.py` "dated after today" 用例的预期；`test_tier_forward.py` 阈值用例改为写入至少 127 个交易日。
- 完整 `pytest` 和 `ruff check` 通过。

## 影响

- 第 4 项会改变 buy_the_dip 旧回测的股数，旧报告不可直接比较。
- 第 5 项共用于前向记录；截至 2026-12-31 只有一笔模拟持仓、没有同日多笔买入，已存的数不受影响。

## 计划审查

2027-01-01 由 Sonnet 审查，提出 7 条（2 条必改），已全部写入上文。

## 完成后的说明

- 实作和代码审查都由 Sonnet 的不同子代理完成；审查结论为通过，完整测试 2087 项通过。
- 风险报告 BLOCKED 时，"今日结论"页只显示阻断原因，不显示警告；底稿和买入前检查照常显示。
- 上线后第一次扫描如果就失败，那一天不会被报告为缺口（此前没有标记可比）。
- 从高档切到中、低档再切回，期间每天都会显示"没有扫描记录（放宽）"。
