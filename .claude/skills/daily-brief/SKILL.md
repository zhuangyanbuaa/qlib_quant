---
name: daily-brief
description: 每天收盘后生成持仓风险简报时使用：更新行情、跑 portfolio risk 底稿、搜索 48 小时内新闻，并写出 data/reports/briefs/<session>.md 与可验证预测。
---

# /daily-brief

在仓库根目录执行。前置条件：已用 `uv run quant journal add-fill` 录入持仓；`.env` 已设置 `QUANT_PORTFOLIO_CASH` 与 `QUANT_PORTFOLIO_CASH_AS_OF`；`configs/portfolio/risk_limits.yaml` 已配置风险限额。
数字的唯一来源是 `portfolio_risk.md`；你只负责新闻、解读与预测，不得重写任何数字。

## 硬规则

- 不得淡化或否决 violations。
- 不给具体下单指令，只给“规则提示 + 可选动作”。
- 不写入 raw 数据。
- 搜索结果与底稿数字冲突时，只能写进第 5 节，不得改动第 2 节。

## 步骤 1：更新行情

symbol 列表：总是取 `uv run quant journal positions` 的 `open_positions[].symbol` 与 SPY,QQQ,SOXX 的并集；再加上 `configs/universe/leverage_overlay_universe.yaml` 中所持杠杆产品（`leveraged_etf_symbol` 或 `alternative_leveraged_etfs`）对应的 `underlying_symbol`；再加上最近（按修改时间）一份 status 不是 BLOCKED 的 `data/reports/daily/*/*/portfolio_risk.json` 里的持仓、underlying、关键价位 symbol。BLOCKED 的底稿一律跳过。`quant journal positions` 失败则报错停止；SYMS 为空则停止，不得退回默认 symbol。

```bash
SYMS=$(uv run python - <<'PY'
import glob, json, os, subprocess, sys
import yaml
res = subprocess.run(["uv", "run", "quant", "journal", "positions"], capture_output=True, text=True)
if res.returncode != 0:
    sys.exit("journal positions failed: " + res.stderr)
held = {p["symbol"] for p in json.loads(res.stdout)["open_positions"]}
s = {"SPY", "QQQ", "SOXX"} | held
for pair in yaml.safe_load(open("configs/universe/leverage_overlay_universe.yaml"))["pairs"]:
    products = {pair.get("leveraged_etf_symbol"), *(pair.get("alternative_leveraged_etfs") or [])}
    if held & products:
        s.add(pair["underlying_symbol"])
ok = []
for f in glob.glob("data/reports/daily/*/*/portfolio_risk.json"):
    r = json.load(open(f))
    if r.get("status") != "BLOCKED":
        ok.append((os.path.getmtime(f), r))
if ok:
    r = max(ok, key=lambda t: t[0])[1]
    for p in r.get("positions", []):
        s |= {p["symbol"], p["underlying"]}
    s |= {k["symbol"] for k in r.get("key_levels", [])}
print(",".join(sorted(s)))
PY
) || exit 1
[ -n "$SYMS" ] || { echo "SYMS empty, stop"; exit 1; }
echo "$SYMS"
uv run quant data update-prices --symbols "$SYMS"; echo "exit=$?"
```

退出码 2（status 为 BLOCKED）→ 只报告输出 JSON 里的 `blocked_reasons`，停止。

## 步骤 2：生成底稿

```bash
uv run quant portfolio risk; echo "exit=$?"
```

stdout 三行：`status: ...`、`portfolio_risk.json` 路径、`portfolio_risk.md` 路径（位于 `data/reports/daily/<session>/<run_id>/`）。退出码 2 → 读该 JSON 的 `blocked_reasons`，只报告它们，停止。记下 JSON 的 `session`、`run_id`、`data_cutoff_utc`，以及 `violations`（列表，可能为空）。

## 步骤 3：网络搜索

覆盖：持仓 underlying（`positions[].underlying`）、行业 ETF、宏观（Fed、CPI/PPI、主要指数、VIX）。限近 48 小时，每条附来源链接。

## 步骤 4：写简报并追加预测

用 Write 工具把你负责的部分写进固定目录 `data/reports/briefs/.tmp/<session>/`：

- `s1.md`：`## 1. 结论`，一句话
- `s3.md`：`## 3. 新闻、基本面、宏观`，带来源
- `s4.md`：`## 4. 情景分析`，含 3 条可验证预测
- `s5.md`：`## 5. 数据冲突与不确定之处`
- `preds.json`：恰好 3 条的数组，每项含非空字符串 `symbol`、`claim`、`horizon`

然后运行（第 2 节由脚本原样拼接 `portfolio_risk.md` 并校验，随后追加预测到 `data/reports/briefs/predictions.jsonl`，该 session 已有预测则不追加，并删除 `.tmp/<session>/` 临时部分）：

```bash
uv run python .claude/skills/daily-brief/assemble.py <步骤 2 的 portfolio_risk.json 路径>
```

脚本退出码非 0（缺文件、preds 不合法、`VERIFY FAILED`）→ 报告错误并停止，不要手工修补数字。成功时打印简报路径、violations 数、追加的预测条数。

## 结尾回报

告诉调用者：简报路径、violations 条数、追加的预测条数（均取自脚本输出）。
