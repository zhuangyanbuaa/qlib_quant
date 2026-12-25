# 自选股：价格断层提示

状态：审查意见已全部采纳（2026-12-26）；代码审查通过，已完成。登记在 `docs/ROADMAP.md` 的计划清单。

## 问题

2026-12-24 的自选股报告里，APH、CRWD、KLAC、MA 的历史价格有断层（拆股前后口径混用，或数据源给错价），
200 日均线和距 52 周高点明显错误，状态却是 `ok`。KLAC、MA 没有拆股记录，`split_basis_mismatches` 查不出。
这 4 只已重新下载；这里补上以后的提示。

## 做法

1. `decision/watchlist.py`
   - 新常量 `PRICE_BREAK_RATIO = 1.8`；`_symbol_states` 增加 `price_break`：最近 252 行内（均线和 52 周高点用到的范围，
     前一日收盘也要在这 252 行内），`max(开盘/前收, 前收/开盘) >= 1.8` 的最近一个交易日，没有则为 None。
     用已过滤坏 K 线的同一份数据，不看 `split_factor`。
   - `_row`：只对 `kind` 为 `equity`、`etf` 判断（杠杆 ETF、指数、收益率的真实跳空可以很大）。
     所有行新增字段 `price_break_session`（ISO 日期或 None）。状态优先级 `stale` > `price_break` >
     `insufficient_history` > `ok`：过期不能被断层盖住。数值照常显示，不清空，不拦截任何规则。
   - `counts["price_break"]` 按 `price_break_session` 非空的行计，不按状态计（过期且断层的行也算）。
2. `apps/decision_dashboard.py`：`_STATUS_LABELS` 加 `"price_break": "价格断层"`；报告任意一行（不只当前分组，按 `futu_code` 去重）
   有 `price_break_session` 时，在分组选择之前用一条 `st.warning` 写明代码、日期，以及"涨跌幅、均线和距高点可能有误，
   请重新下载历史价格；已重新下载的，修订只进入下载之后的交易日报告"。旧报告没有新字段时不报错、不提示。
3. 测试与登记。

## 阈值依据（2026-12-24，199 只自选股，最近 252 个交易日）

- 重新下载前的坏数据：KLAC 10.11，CRWD 4.00，MA 3.30 和 3.06，APH 1.99。
- 普通股票和 ETF 的真实跳空最大 1.47（HIMS）；杠杆 ETF 到 1.97（NVDS），所以排除。
- 限制：1 拆 1.5 之类的小比例查不出来；真实隔夜涨跌接近一倍时会误报，标记最长保留 252 个交易日。代码用 `shortcut:` 注明。

## 不做

- 不自动重新下载，不改抓取、买入规则、`build_technical_features`、恐慌扫描；不发 Telegram。

## 测试

- 拆股断层（没有拆股记录）→ `price_break`、日期正确、数值仍在、`counts` 正确；向上和向下两个方向。
- 两天坏价（MA 型）→ 命中，日期是恢复那天。
- 隔夜 1.5 倍、以及开盘正常但当日收盘腰斩 → `ok`。
- 同样的断层：杠杆 ETF、指数 → 不命中；断层且过期 → 状态 `stale`，但 `price_break_session` 和 `counts` 仍有。
- 窗口边界：断层在倒数第 253 与 252 行之间 → `ok`；在倒数第 252 与 251 行之间 → 命中。
- 修订晚于 `as_of` 截止时间 → 该 `as_of` 仍命中；截止时间包含修订的下一个 `as_of` → 不命中。
- `as_of` 之后的数据不影响结果（已有打乱未来的测试继续通过）。
- 看板：显示中文标签；命中在非默认分组也提示，同一代码只列一次；旧报告不报错、不提示。

## 验收

- 全部测试（分组并行）和 `ruff check` 通过；不运行 `ruff format`；不提交；不写 `data/`。
- 真实数据只读核对（只读连接查询 + `build_watchlist_rows`；不跑 `run_watchlist_workflow`，它会写 `data/`）：
  `as_of=2026-12-24` 只命中 APH、CRWD、KLAC、MA；`as_of=2026-12-28`（截止时间包含重新下载）命中 0 只。
- `apps/decision_dashboard.py` 有别的会话未提交的改动（`tempfile` 和 `_load_local_news`），不得改动或覆盖。
