# 情绪看板加 GEX 和 DIX

日期：2026-12-30。用户 2026-12-30 要求写本计划。状态：**v3，已吸收两轮审查意见，用户 2026-12-30 已批准；代码已完成，待首次真实运行核对。**
只显示，不占路线图步骤；不产生买卖信号，不恢复策略研究。

## 目标和完成标准

情绪看板多两行：GEX（做市商 Gamma 估算）和 DIX（场外卖空占比），各有当前值、数据日期、5 年分位、极端标记。

完成标准：`.venv/bin/python -m pytest -q` 和 `ruff check .` 与开工前相比没有新增失败；冒烟
`tests/integration/test_info_refresh_smoke.py` 走通"假 CSV → adapter → raw Parquet → view → board.json"；
测试不联网；第一次正常收盘日的真实运行后，看板两行的数据日期等于当天交易日
（来源当晚推迟发布时，应显示"过期"且该步为 FAILED，次日运行补上）。

## 为什么只显示

2011-05 至 2020-12 的检验（研究期，没有使用 2021 年以后的数据；主检验判据在运行前写定）：

| 检验 | 结果 |
|---|---|
| GEX 分位（1 年）加进"VIX + 近 20 日、5 日波动率"，预测未来 5 日波动率（2014–2020 滚动样本外） | 均方误差降 8.8%，90% 区间 4.2%–13.2%，通过 |
| 同上，预测 21 日 | 误差增加 1.4%，不通过 |
| GEX 用 5 年分位（看板的口径，事后补查） | 5 日降 6.5%，区间 1.2%–11.6%；21 日增加 3.7%，区间全在变差一侧 |
| GEX（1 年分位）晚一天才拿到，5 日（事后补查） | 降 6.8%，区间 3.0%–10.4% |
| 回调 ≥3% 时 DIX ≥45%，对比其他回调日的后续涨幅 | 21 日 3.7% 对 2.0%，42 日 7.1% 对 3.8%，通过预设判据 |
| 上一条扣除 VIX 和跌幅的影响（事后补查） | 21 日区间含 0；42 日勉强不含 0；去掉 2018 年基本消失；21 日独立事件只有 14 次，8 次上涨 |

GEX 只说明短期波动，不说明方向。DIX 证据不稳，45% 也可能是从同一段历史里挑出来的，所以看板**不显示 45% 门槛**，
也不写"抄底"之类的提示。今后要让 GEX 参与任何提示，另写计划。
CSV 的历史行可能被来源修订过，检验用的不是当时能看到的版本，结果可能偏好。
程序、输入和输出在 `data/reports/gex_dix_check/`（不提交）；价格快照 `e0ab4619-de90-4bb7-8a96-409427464fe1`。

## 事实（2026-12-30 核对）

- 地址 `https://squeezemetrics.com/monitor/static/DIX.csv`，无需账号。表头 `date,price,dix,gex`；3939 行，2011-05-02 至
  2026-12-29，日期递增无重复，无空值；dix 0.331–0.552，gex −75 亿至 +242 亿；226 KB。
- [条款](https://squeezemetrics.com/monitor/terms)书面允许自动下载、保留并用于自己的分析和软件；不得转发或镜像整份文件。
  发布图表或摘录须注明 SqueezeMetrics 并链接源文件。
- [更新指引](https://squeezemetrics.com/monitor/docs#public-dix-gex-csv)：交易日首次检查在美东 18:10–18:40；没有新行时至少隔 15 分钟
  再查；遇 429 / 503 要退避；尽可能用条件请求；历史行可能被更正。12-29 的文件更新于美东 17:59。
- 自动作业 `info` 现在是收盘 +60 分钟（美东 17:00），早于发布时间。
- `SurveyObservation` 要求 `available_at_utc` 等于抓取时间；`query_survey_observations` 按 (series_id, observation_date)
  取截止时间前最新一次抓取，修订因此能正确按时点读取。

## 设计

- **G1 adapter** `ingestion/squeezemetrics.py`，仿 `cftc_cot.py`：一次 GET 整份文件，transport 可注入。
  `source="squeezemetrics"`，`source_version="squeezemetrics-dix-csv-v1"`，抓取和可用时间都是响应到达后的时间。
  整份先校验再返回，任何一行不合格就整份拒收（`ProviderError`）：表头完全一致；日期为 ISO 格式且严格递增；
  dix 在 (0, 1)；gex 有限。晚于抓取当日（纽约日期）的行跳过并计数。`price` 列不存。
  响应正文最多读 5 MB，超出即拒收。**截断检查**：正文字节数须等于 `Content-Length`（有此响应头时），正文须以换行结尾，
  至少有一行数据，最新日期不得早于已存的最新日期；任一不符就整份拒收。User-Agent 用通用名称，不含项目名。
- **G2 配置** `configs/sources/squeezemetrics.yaml`：`calls_per_minute: 5`、`daily_call_budget: 5`、`timeout_seconds: 30`、
  `retry.attempts: 1`。请求内不重试，每个交易日最多 2 次自动请求（`info` 作业本身最多 2 次尝试）。
- **G3 存储** 复用 `survey_observations` 表，不改 schema。series_id 为 `SQZME_DIX`（units `fraction`）和
  `SQZME_GEX`（units `usd_estimate`）；`SurveyObservation` 的 series_id 正则加 `SQZME`，说明文字从"每周"改为"每周或每日"。
  只追加新日期和数值有变化的行（与已存的最新一次抓取比较）；首次约 7,900 行，之后每天 2 行。
  返回 `rows`、`revised`、`skipped_future`、`latest_observation`。
  步骤状态：
  - 已有当天交易日的行：SUCCESS。
  - 没有：FAILED（`not_published`），已收到的行照常保存，由下一次尝试再查。正常收盘日 18:00 前手动运行也算 FAILED，
    否则当晚的定时运行会跳过这一步。
  - 没有，但当天提前收盘且还不到美东 18:00：SUCCESS，看板标"过期"。
  - 429 / 503：SKIPPED（`rate_limited`），当晚不再请求，看板标"过期"。adapter 要把这两种与其他 5xx、网络错误分开；后者为 FAILED。
- **G4 抓取步骤** `info_sources.squeezemetrics` 加 `build_squeezemetrics_adapter`；`STEPS` 的抓取阶段**第一步**是 `squeezemetrics`。
  作业的重试时间从任务开始算起（开始 +15 分钟），放在第一步才能保证两次请求隔够 15 分钟；放在最后可能只隔一两分钟。
  同一次 tick 里前面还有别的任务时仍可能不足，所以步骤结果记下请求时间：重试时离 15 分钟
  还差不超过 120 秒就等够再请求（启动快慢会造成几秒误差），差得更多才不请求、返回 FAILED。
  请求出错时在 `info_sources` 里捕获并返回结果，带上请求时间；直接抛出会丢掉它。首次尝试中途被杀时没有记录，重试会立即请求，接受。
  不加单独的 CLI，手动用 `quant automation info-refresh`。
- **G5 看板** 作为每日指标放进 `indicators`（不是 `surveys`），名称 `gex`、`dix`：从 survey 读取结果取出序列，按交易日对齐后交给现有
  `indicator_entry`，自动得到 5 年分位、`stale`、`missing`、`extreme`。GEX 可以为负，不能套用 `_level` 的"大于 0"过滤。
  `SOURCES` 加两项，写明 SqueezeMetrics 和文件地址。
- **G6 显示文字** 只加在 `apps/decision_dashboard.py`：`gex` = "GEX 做市商 Gamma（十亿美元，估算）"，`dix` = "DIX 场外卖空占比（估算）"。
  GEX 在 `board_to_rows` 里换算成十亿美元并保留两位小数，名称相应写"十亿美元"；board.json 存原值。
  页面加一行说明："GEX 低或为负时，未来几天波动往往更大，不代表涨跌方向；DIX 只供参考。"并附来源链接。
- **G7 时间** `DailySchedule` 加 `info_after_close_minutes`（默认 60，范围同 `after_close_minutes`），`daily.yaml` 设为 150，
  即正常收盘日美东 18:30 首查、约 18:45 后可再查一次。以交易所日历的实际收盘为准，美东夏令时自动正确。
  代价：
  - 四个信息看板比现在晚 90 分钟（东京时间约 07:30，美东冬令时约 08:30）；日报、周报时间不变。
  - **期权快照也在 `info` 里，同样晚 90 分钟，而且无法补抓。** 盘后更晚的 Yahoo bid/ask 是否变差没有验证；
    上线后前 5 个交易日看期权看板的 `no_usable_atm` 和 `stale_quote` 数量，多数标的不可用就改回 60 并重新设计。
  - 当晚没发布时 `info` 会记为 DEGRADED，不影响其他步骤。
  提前收盘日（13:00 收盘）在美东 15:30 首查，拿不到当天的数，下次运行补上。
- **G8 隔离** `test_layer_boundaries.py` 的 `MACRO_NAMES` 加 `SQZME_` 和 `ingestion.squeezemetrics`，
  保证 strategy、features、backtest、decision 都不引用。

## 要改的地方

- 新增：`ingestion/squeezemetrics.py`、`configs/sources/squeezemetrics.yaml`、`tests/unit/test_squeezemetrics.py`、
  `tests/fixtures/squeezemetrics/`（**自造的少量行**，不复制来源文件）。
- 修改：`domain/models.py`、`ingestion/factory.py`、`operations/info_sources.py`、`operations/info_refresh.py`、
  `operations/scheduling.py`、`operations/session_jobs.py`、`configs/operations/daily.yaml`、`board/sentiment.py`、`apps/decision_dashboard.py`。
- 现有测试：`test_info_refresh.py`、`test_info_refresh_smoke.py`（注入假 transport，否则会联网）、`test_sentiment_board_smoke.py`（实作时补列）、`test_sentiment_board.py`
  （指标从 8 个变 10 个）、`test_dashboard_sentiment.py`、`test_layer_boundaries.py`、`test_arrival_time.py`。
- 文档：`docs/daily-runbook.md`、`docs/daily-runbook.zh.md` 的 `info` 时间和抓取清单；
  `2026-12-12-conservative-rotation.md` 的"Not built: … gamma exposure"注明本计划的例外（只限指数级、只显示）。

## 测试

1. 解析：正常文件；表头不符、HTML 页面、日期重复或倒序、dix 越界、gex 为 nan、超过 5 MB、
   字节数少于 `Content-Length`、结尾没有换行、只有表头、最新日期倒退，都整份拒收且不写入。
2. 时点：抓取前的截止时间看不到任何行；某日数值被修订后，修订前的截止时间仍读到旧值。
3. 追加：同一文件抓两次，第二次写 0 行；改一行，只写那一行，旧行仍在；数值 A→B→A 时第三次也要写入，最新值读到 A。
4. 看板：GEX 为负时正常显示；缺最后一天标 `stale` 且不标极端；完全没有数据标 `missing`；其余 8 个指标不变。
5. 时间：配置 150 时 `info` 在收盘 +150 分钟到期，`daily` 和 `weekly` 仍是 +60；夏令时切换前后各一例；提前收盘一例。
6. 状态：18:30 没有当天行 → FAILED 且旧行已存；第二次拿到 → SUCCESS；提前收盘日没有当天行 → SUCCESS；
   429 → SKIPPED 且第二次不请求；距上次请求 899 秒 → 等够后请求，
   10 分钟 → 不发请求（等待函数可注入，测试不真等）；网络错误后结果里仍有请求时间。任何失败都不影响其他步骤和看板。
7. 显示：GEX 换算成十亿美元，board.json 仍是原值。

## 步骤

| # | 步骤 | 类别 | 执行者 |
|---|---|---|---|
| 1 | G1–G4、G8 和对应测试 | 实作 | Sonnet（`/coding-task-handoff`） |
| 2 | G5–G7、文档和对应测试 | 实作 | Sonnet（`/coding-task-handoff`） |
| 3 | 全量 pytest、ruff、改动范围、确认测试不联网 | 操作 | Haiku |
| 4 | 代码审查 | 审查 | 与实作不同的模型 |
| 5 | 检查点：报告结果，等用户决定是否提交；提交并跑过一次 `info` 后核对真实数据 | 汇报 | 主 session |

## 不做

个股 GEX、Gamma 墙、Vanna / Charm、暗池大单、"命中几项"的共振打分、DIX 45% 提示、Telegram 推送、条件请求
（每天最多两次、每次 226 KB；若改成多次轮询再加）。

## 用户决定（2026-12-30 均已批准）

- [x] 批准把"明确不做 Gamma 暴露"放宽为：可以显示指数级 GEX，仍不得进入任何规则。
- [x] G7：`info` 推迟到收盘 +150 分钟（建议），期权快照也随之晚 90 分钟。不推迟的话，GEX 和 DIX 会每天晚一天并一直标"过期"。

## 审查记录

第 1 轮（Sonnet，8 条，结论 reject）：全部采纳，改法有两处不同。
1. 当天没发布时当晚不补抓 → G3 改为 FAILED 触发第二次尝试；时间取 +150 而不是建议的 +165，仍在来源建议的首查窗口内。
2. 两次请求可能只隔一两分钟 → 移到抓取第一步，并加 15 分钟检查；没有采用"在任务里等待"。
3. 截断的响应能通过校验 → G1 截断检查；没有采用"行数不得减少"，以免来源删除错误行后永远拒收。
4. 期权快照也被推迟 → 写进 G7 和用户决定。5. A→B→A 测试。6. GEX 显示单位。7. 检验口径。8. 时区表述。

第 2 轮（同一审查官，只看改动）：剩 1 条 major，15 分钟检查可能因几秒误差吃掉唯一一次重试 → 差 120 秒以内改为等待；
另 3 条小问题（保留请求时间、中途被杀、区分 429/503）一并写入。审查官说明改后可过，不必再审全文；最后这次修改没有再送审。

代码审查（Haiku；Fable 需要额外付费额度，没有跑成）：1 条 major，正常日 18:00 前手动运行会让当晚定时运行跳过 → 改 G3 状态规则并加测试。
3 条 minor：补测试、改文字；"写入失败时丢失请求时间"不改，重试本来就隔 15 分钟。
