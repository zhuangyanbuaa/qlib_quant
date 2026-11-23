"""Print the comma-separated symbol list for the daily price update."""

import glob
import json
import os
import subprocess
import sys

import yaml


def build() -> set[str]:
    res = subprocess.run(
        ["uv", "run", "quant", "journal", "positions"], capture_output=True, text=True
    )
    if res.returncode != 0:
        sys.exit("journal positions failed: " + res.stderr)
    held = {p["symbol"] for p in json.loads(res.stdout)["open_positions"]}
    s = {"SPY", "QQQ", "SOXX"} | held
    with open("configs/universe/leverage_overlay_universe.yaml") as fh:
        pairs = yaml.safe_load(fh)["pairs"]
    for pair in pairs:
        products = {
            pair.get("leveraged_etf_symbol"),
            *(pair.get("alternative_leveraged_etfs") or []),
        }
        if held & products:
            s.add(pair["underlying_symbol"])
    with open("configs/portfolio/risk_limits.yaml") as fh:
        overrides = (yaml.safe_load(fh) or {}).get("leverage_overrides") or {}
    for symbol, spec in overrides.items():
        if symbol in held:
            s.add(spec["underlying"])
    ok = []
    for f in glob.glob("data/reports/daily/*/*/portfolio_risk.json"):
        with open(f) as fh:
            r = json.load(fh)
        if r.get("status") != "BLOCKED":
            ok.append((os.path.getmtime(f), r))
    if ok:
        r = max(ok, key=lambda t: t[0])[1]
        for p in r.get("positions", []):
            s |= {p["symbol"], p["underlying"]}
        s |= {k["symbol"] for k in r.get("key_levels", [])}
    return s


def main() -> None:
    symbols = build()
    if not symbols:
        sys.exit("symbol list empty")
    print(",".join(sorted(symbols)))


if __name__ == "__main__":
    main()
