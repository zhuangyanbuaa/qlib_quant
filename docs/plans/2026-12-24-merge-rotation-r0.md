# 合并 `copilot/rotation-r0`（路线图第 2 步）

状态：已完成（2026-12-24），用户同意后落地到本地 `dev`（`d32ad8ad`、`a041b9c0`），未推送。
测试 1276 个，通过 1275；另 1 个只因克隆没有 `.venv` 失败，补上后通过。真实数据库副本升级、旧备份恢复、
真实报告打开看板均通过。未联网实抓 `^VVIX`、`^SKEW`。

## 目标

把远端 `copilot/rotation-r0`（`e42f15a6`，R0 / R1 代码和 B1 / B3 / B5）并进本地 `dev` 的全部改动，
两边的行为都不丢，轮动计划只剩一份。

## 在哪里做

自动任务每 60 秒读一次主工作目录，合并中的冲突标记会让它报错。所以只在临时克隆里做：
`/private/tmp/claude-501/s/754053553833/scratchpad/merge-r0`，分支 `merge-r0`，合并已开始、未提交。
主工作目录的代码和配置不动，等用户同意提交后再落地。

## 步骤

M1. **`universe/config.py`**：保留两边全部的类和函数（`Futu*`、`RotationLeaders*`、`E1Config`、
`ExitsConfig`、`RotationConfig`、`load_rotation_config`）。

M2. **轮动名单只留一套加载代码**（本地格式和严格校验）。
- `configs/universe/rotation_leaders.yaml` 用本地版本，名单和日期不改。
- 删除 `src/quant_system/universe/rotation_leaders.py` 和 `tests/unit/test_rotation_leaders.py`。
- `RotationLeadersConfig` 加：同一代码不能出现在两个板块（远端有、本地没有的检查）；
  `symbols_for(sector) -> tuple[str, ...]`，保持文件里的顺序；
  `stale_reviews(as_of) -> tuple[str, ...]`，`review_date` 满 120 天（含）就给一条提醒文字。
- `cli.py` 的 `_options_symbols` 改用 `load_rotation_leaders_config()`。名单现在有 8 只，
  原来是空模板，所以 `options snapshot` 会真的抓这 8 只，核对不超过 `options.yaml` 的调用上限。
  名单加载或校验失败时打警告、只抓持仓，不能让持仓的快照也丢掉（期权历史补不回来）；加一条测试。
- 提醒要有人看得到：`decision/watchlist.py` 把 `stale_reviews(as_of)` 放进 metadata
  `leader_review_warnings`，"自选"页有提醒时用 `st.warning` 显示。旧报告没有这个字段也不能报错。
- 测试移到 `test_futu_watchlist_config.py`：119 / 120 / 121 天边界、跨板块重复、`symbols_for` 顺序；
  报告和页面各一条提醒测试。

M3. **行情标的**：`configs/sources/prices.yaml` 恢复成本地版本。`^VVIX`、`^SKEW` 加进
`configs/reports/daily_digest.yaml` 的 `proxies`（`group: market`）。
`test_options_adapter.py`、`test_rotation_config.py` 里对 `default_symbols` 的断言改为：
需要的代码在 `prices.yaml` ∪ `proxies` 里。另加一条测试：轮动配置、情绪面板和两个闸门要用的全部代码都在这个并集里。

M4. **`features/technical.py`**：git 自动合并后 `high_close_252` 算了两遍。只留一份，用
`config.high_close_window`（默认 252），不进 `required_features`。远端的 `ma200_slope20`、
`high_close_50_prior` 和缺口处重启平滑的逻辑全部保留。

M5. **`decision/journal.py`、`storage/sqlite.py`、`cli.py journal add-fill`**：
- 清仓后再买：信号、止损、目标、首次 / 最近录入时间和 `strategy` 全部重置。
- 远端的初始状态缺少键，合并后任何成交顺序都不能出现 `KeyError`。
- `add-fill` 先试算、后写入的检查保留；试算用的那笔也带 `strategy`。
- `record_manual_fill` 传 `strategy`；`backup_journal` 保留，并把 `signal_log` 加进备份的表。
- 旧库升级测试：没有 `strategy` 列的旧库 → 打开后加列 → 旧成交还在 → 备份包含新列。
- **恢复步骤**：合并后表多一列，旧备份的列数和顺序可能不同，`SELECT *` 会报错或错位。
  三份手册里的恢复语句改为写明列名（以备份里的列为准）。用两种旧备份在临时库上实测：
  没有 `strategy` 列的、`strategy` 在最后一列的，恢复到新建的库里逐列比对。

M6. **`apps/decision_dashboard.py`**：11 个标签页，顺序为原有 8 个、Sentiment、Options、自选（自选仍在最后）。
更新 `test_dashboard_watchlist.py` 的数量断言。

M7. **`tests/unit/test_layer_boundaries.py`**：合成一份，用远端的 `BANNED_BY_LAYER`
（已包含本地所有规则，逐层核对），加上本地的 `NO_READ` 测试和 `test_ban_map_catches_new_rules` 覆盖的情况。
`test_technical_features.py` 保留两边全部测试。

M8. **轮动计划文档**：以远端 v3.1 为底。
- 带上 "Daily conclusion page" 一节、`rotation_leaders.yaml` 的读取方说明、名单"已填好"。
- R4 的页面顺序改为指向 "Daily conclusion page"；R2b 的 "Size is a display hint only" 改为不显示仓位大小。
- Telegram 每日收盘消息以 "Daily conclusion page" 为准（只发结论句），R4 那句改成一致。
- "Daily conclusion page" 里 `unknown` 显示为"旧规则（buy_the_dip 出场）"，与 v3.1 R1.4 相反
  （只有 `buy_the_dip` 保留旧出场，`unknown` / `manual` / `mixed` 用移动止损）。改为按 R1.4 显示，
  并列入 **待用户随 v3.1 一起批准**。
- 清掉过期引用：该节里的 "review item 3 / 20"、"Display design" 改成 v3.1 的对应小节；已写好的
  R0.2 / R0.3 / R0.5 / R0.6 去掉 todo（先在代码里核实），没做的保留；读取方说明加上 `options snapshot`；
  B3 / B5 子计划里 `^VVIX` / `^SKEW` 的位置改为 `proxies`。
- R0.2 写明行情标的放在 `proxies`，不放 `prices.yaml`。
- R0.6 的格式说明改成本地格式，校验为"数量必须正好"。
- 补上等权回退的缺口，标明 **待用户随 v3.1 一起批准**：
  - 调仓日 = 每月最后一个交易日，收盘判断，下一开盘成交。
  - ETF 出场：调仓时不再满足条件，或大盘开关离开 UP，下一开盘卖出。清出后等下一个调仓日才买回，
    开关中途回到 UP 也不立即买。
  - R3 的"母 ETF 活跃"= 在 t 收盘时回退组合仍持有该 ETF。
  - R3 个股出场沿用 R2 选中的变体；变体 (b) 去掉排名条件，其余不变。母 ETF 被移出只停止新买入。
  - R4 照此显示；排名只展示，不产生动作。
- 不改任何判据、参数或已写的结果。

M9. **`docs/ROADMAP.md`**：等落地时再更新，克隆里先不改。

## 不能碰

主工作目录；`data/`；任何策略参数和判据；`.env`。不运行 `ruff format`，不联网，不推送。

## 验收

- 没有冲突标记；`git diff --check` 干净；`ruff check` 通过。
- 全量测试通过；数量 ≥ 962 加上远端新增的，少掉的测试逐条说明原因。
- 本地 `dev` 和远端分支各自的改动逐文件核对：除了上面写明要删的，没有丢失。
- 端到端冒烟（AGENTS.md）和远端各自的 smoke 测试通过。
- 主目录 `.venv` 默认导入主目录的旧代码。pytest 以外的命令一律带 `PYTHONPATH=<克隆>/src`，
  并先断言 `quant_system.__file__` 在克隆内，否则结果不算数。
- 用真实 `operations.sqlite` 的**副本**升级一次：12 笔成交逐列一致，持仓结果和升级前一致。
- 用真实行情只读比较合并前后的特征：没有缺口的标的 `rsi14` / `atr20` / `adx14` 完全相同；
  有差异的列出标的和原因，并说明是否改变任何已有策略的信号。

## M10 落地（需要用户同意提交，实作代理不做）

1. 主目录先提交第 1 步（自选股 + 审计修复）。
2. 核对该提交的文件树与克隆快照一致（计划文件除外）；中途有别的改动就先并入克隆重测。
3. 以"该提交 + `e42f15a6`"为父提交重做合并提交，不带入一次性的快照提交。
4. 避开整分钟的自动任务：先请用户同意暂停定时任务，快进主目录，再恢复。
5. 更新路线图。首次运行会给 `operations.sqlite` 加 `strategy` 列，之前先备份整库。
