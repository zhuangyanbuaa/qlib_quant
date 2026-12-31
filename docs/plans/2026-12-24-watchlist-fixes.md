# 自选股剩余问题修复

来源：2026-12-24 对 `2026-12-23-futu-watchlist-dashboard.md` 实作的核对和页面检查。状态：Sonnet 审查一次（6 条意见，全部采纳），已完成，未提交。
前提：`2026-12-24-audit-must-fix.md` 已完成（它让 22 只有旧标记的美股恢复完整历史）。
只影响展示，不进入任何策略、回测或拦截规则。

## 已核实的事实

- 价格只按纽约交易日存。非美股因假期不同，按"缺几个纽约交易日"数，近一年任一窗口最多缺：
  2 行 5 天、6 行 6 天、21 行 6 天、50 行 9 天、200 行 17 天、252 行 23 天。现在统一只允许 10 天，
  所以 `^N225 ^KS11 002594.SZ 601127.SS 688256.SS 8035.T 285A.T 7203.T` 被误标为历史不足。
- 自选股里的美股在上述所有窗口都不缺（按第 4 条修好后的规则计算）。
- `tests/unit/test_watchlist_cli.py` 从 `tests/integration` 引入函数，单独跑时找不到；`uv run pytest` 也找不到 `apps`、`scripts`。
- 装的 Streamlit 是 1.60.0，`st.dataframe` 有 `placeholder` 参数。

## 改动

### 1. 缺口检查（`src/quant_system/decision/watchlist.py`）

- 去掉 `MAX_WINDOW_GAP_SESSIONS`。`n` 行的窗口允许缺 `n // 20` 个纽约交易日；`is_approximate` 的代码再加：
  `n <= 21` 时 7，否则 12。
  （美股：2 行和 6 行 0，21 行 1，50 行 2，200 行 10，252 行 12。非美股：2 和 6 行 7，21 行 8，50 行 14，200 行 22，252 行 24。）
- 检查用到所有窗口：MA50（50）、MA200（200）、52 周高（252）、1/5/20 日涨跌（2、6、21 行）。超限的值设为空。
- `ok` 还要求 MA50 不为空；否则为 `insufficient_history`。涨跌幅为空不改变状态。
- 行数不够时的行为不变。
- 非美股长假时不算过期：`is_approximate` 的代码滞后超过 6 个纽约交易日（美股仍是超过 1 个）才记 `stale`，`lag_sessions` 不变；代价是非美股行情真的断了，最多要过 6 个交易日才显示出来。

### 2. 显示自选行情的抓取状态

- `run_watchlist_workflow` 增加 `watchlist_prices_status: str | None = None`，写进 `metadata`。
- `src/quant_system/operations/pipeline.py`：`_write_watchlist_report` 传入 `stages.get("watchlist_prices", {}).get("status")`。
- `apps/decision_dashboard.py`：说明行在"上下文行情"后加"自选行情 <状态>"，缺失时显示"未知"（旧报告没有这个字段，不能报错）。
  状态是 `BLOCKED`、`FAILED`、`UNAVAILABLE` 之一时，用 `st.warning` 提示"自选行情抓取异常，数据可能不是最新"。
  `DEGRADED` 不提示：只要有补行、丢弃非交易日行之类的例行告警就会是它，个别代码过期由该行的"过期"体现。
- 手动运行 `quant decision watchlist` 和 replay 都不抓自选行情，所以显示"未知"，这是预期行为。
- 每日运行的整体状态规则不变：自选行情失败仍不影响主日报。

### 3. 表格显示（`apps/decision_dashboard.py`）

- `st.dataframe(..., placeholder="—")`，空值不再显示 "None"。MA50/MA200 为空时传 `None` 而不是 `""`，同样显示"—"。
  走势列为空时是空白，可以接受。
- 状态列用中文短词：`ok` 正常、`stale` 过期、`insufficient_history` 历史不足、`no_mapping` 仅富途、`no_data` 无数据；
  未知值原样显示。报告 JSON 里的值不变。

### 4. 测试路径（`pyproject.toml`）

`pythonpath = ["src", ".", "tests/integration"]`。README 的 `uv run pytest` 因此可以直接用（审计第 9 条），不用改 README。

## 测试

1. 非美股缺 20 天（缺口在最近 50 行之外、200 行之内）→ `ok`；同样位置缺 40 天 → `insufficient_history`。
   用单独的代码或 `extra`，不要给 `0700.HK` 加行情（现有用例要求它是 `no_data`）。
2. 美股最近一段缺 1 天且落在 2 行窗口内 → `change_1d` 为空，MA50 仍有值；50 行内缺 5 天、200 行内也只缺 5 天 →
   `ma50_state` 为空、`ma200_state` 有值、状态 `insufficient_history`。现有 GAP、MID、SHORT 用例保持通过。
3. 每日流程：抓取成功、抛错两种情况，`watchlist.json` 的 `watchlist_prices_status` 分别等于该步骤的状态，整体状态不受影响。
4. 看板：状态是中文（现有断言 `"no_mapping"` 改为"仅富途"）；`UNAVAILABLE` 有提示、`DEGRADED` 没有；旧报告没有该字段时不报错、显示"未知"。
5. `uv run pytest tests/unit/test_watchlist_cli.py` 单独能过；`uv run pytest --collect-only -q` 没有收集错误。

## 验收

- 新旧测试全过，`uv run ruff check` 通过（不运行 `ruff format`）。
- 用真实行情只读试算（报告写到临时目录）：上面 8 只为 `ok`，TSM、ASML 为 `ok`；
  剩下的 `insufficient_history` 只能是上市不满 252 个交易日的代码，列出名单。
- Haiku 看页面：没有 "None"，状态列不被截断，看得到自选行情状态（用带状态值的临时报告目录）。
- 不改 `data/`、`.env`、`configs/`；不提交、不推送。
