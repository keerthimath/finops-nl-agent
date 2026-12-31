#!/usr/bin/env python3
"""Turn the enabled rules into self-contained KQL queries for Data Factory (pipeline/rules.json).

    python pipeline/build.py          # run after changing anything in rules/, then redeploy pipeline/main.bicep

Each query returns one row per Teams message (column Message = the JSON to post), or no rows when there is nothing to say.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import notify  # noqa: E402

LINK = "__DASHBOARD_LINK__"   # filled in by main.bicep


def function(rule: dict) -> str:
    """The rule as a KQL function of lagDays, so the digest can replay the daily rules for each day of the week."""
    rule = {**rule, "parameters": {k: v for k, v in rule["parameters"].items() if k != "lagDays"}}
    return f"let {rule['id'].replace('-', '_')} = (lagDays:long) {{\n{notify.render_query(rule).rstrip()}\n}};\n"


def compile_rule(rule: dict, rules: list[dict], lag: int | None = None) -> str:
    def lib(name):
        return (notify.RULES / "lib" / name).read_text(encoding="utf-8")

    lag = rule["parameters"]["lagDays"] if lag is None else lag
    name = rule["id"].replace("-", "_")
    head = f"let ruleTitle = {json.dumps(rule['title'])};\nlet link = '{LINK}';\n" + lib("teams.kql")
    if rule.get("kind") != "digest":
        kql = head + function(rule) + f"{name}({lag})\n" + lib("teams-alerts.kql")
    else:
        daily = [r for r in rules if r["enabled"] and r["schedule"] == "daily"]
        calls = [f"({r['id'].replace('-', '_')}({lag + back}) | extend RuleNo = {i})" for i, r in enumerate(daily) for back in range(7)]
        kql = (head + "".join(map(function, daily)) + function(rule) + f"let lag = {lag};\nlet items = materialize({name}(lag));\n"
               + "let weekAlerts = union\n    " + ",\n    ".join(calls) + ";\n" + lib("teams-digest.kql"))
    kql = "\n".join(line for line in kql.splitlines() if not line.lstrip().startswith("//")) + "\n"
    if "@{" in kql:
        raise SystemExit(f"{rule['id']}: Data Factory would read '@{{' in the query as an expression")
    return kql


def build() -> str:
    rules = notify.load_rules()
    return json.dumps([{"id": r["id"], "title": r["title"], "schedule": r["schedule"], "query": compile_rule(r, rules)}
                       for r in rules if r["enabled"]], indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    (HERE / "rules.json").write_text(build(), encoding="utf-8")
