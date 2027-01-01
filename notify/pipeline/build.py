#!/usr/bin/env python3
"""Turn the enabled rules into self-contained KQL queries for Data Factory (pipeline/rules.json).

    python pipeline/build.py          # run after changing anything in rules/, then redeploy pipeline/main.bicep
    python pipeline/build.py channels ../scripts/teams.yaml [team ...]     # one channel per RLS team (channels.local.json)

Each query returns one row per Teams message (column Message = the JSON to post), or no rows when there is nothing to say.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import notify  # noqa: E402

# filled in by main.bicep, per channel. A query whose SCOPE isn't filled in doesn't run, so it can't show too much.
LINK, SCOPE, CHANNEL, REPORT = "__DASHBOARD_LINK__", "__SCOPE__", "__CHANNEL__", "__REPORT__"
REPORT_ITEMS = 15   # rows per section in the report file; the card shows the rule's topItems


def function(rule: dict) -> str:
    """The rule as a KQL function of lagDays, so the digest can replay the daily rules for each day of the week."""
    rule = {**rule, "parameters": {k: v for k, v in rule["parameters"].items() if k != "lagDays"}}
    query = notify.render_query(rule, scope=SCOPE if "hubCosts()" in rule["query"] else "").rstrip()
    return f"let {rule['id'].replace('-', '_')} = (lagDays:long) {{\n{query}\n}};\n"


def compile_rule(rule: dict, rules: list[dict], lag: int | None = None) -> str:
    def lib(name):
        return (notify.RULES / "lib" / name).read_text(encoding="utf-8")

    lag = rule["parameters"]["lagDays"] if lag is None else lag
    name = rule["id"].replace("-", "_")
    head = f"let ruleTitle = {json.dumps(rule['title'] + CHANNEL)};\nlet link = '{LINK}';\n" + lib("teams.kql")
    if rule.get("kind") != "digest":
        costs = "hubCosts()" in rule["query"]
        kql = (head + (lib("no-data.kql") if costs else "") + function(rule) + f"{name}({lag})\n" + lib("teams-alerts.kql")
               + (f"| union (noData({lag}))\n" if costs else ""))
    else:
        daily = [r for r in rules if r["enabled"] and r["schedule"] == "daily"]
        calls = [f"({r['id'].replace('-', '_')}({lag + back}) | extend RuleNo = {i})" for i, r in enumerate(daily) for back in range(7)]
        longer = {**rule, "parameters": {**rule["parameters"], "topItems": REPORT_ITEMS}}
        kql = (head + "".join(map(function, daily)) + function(longer) + f"let lag = {lag};\nlet withReport = {REPORT};\n"
               + f"let reportItems = materialize({name}(lag));\n"
               + "let items = materialize(reportItems\n    | order by Section asc, Currency asc, iff(Section in ('up', 'down'), abs(Current - Previous), Current) desc, Name asc\n"
               + "    | extend Rank = row_number(1, prev(Section) != Section or prev(Currency) != Currency)\n"
               + f"    | where Rank <= {rule['parameters']['topItems']} or Section == 'day' | project-away Rank);\n"
               + "let weekAlerts = materialize(union\n    " + ",\n    ".join(calls) + ");\n" + lib("report.kql") + lib("teams-digest.kql"))
    kql = "\n".join(line for line in kql.splitlines() if not line.lstrip().startswith("//")) + "\n"
    if "@{" in kql:
        raise SystemExit(f"{rule['id']}: Data Factory would read '@{{' in the query as an expression")
    return kql


def build() -> str:
    rules, out = [r for r in notify.load_rules() if r["enabled"]], []
    team_rules = [r for r in rules if not r.get("allSubscriptionsOnly")]   # a team's digest must not list other rules' alerts
    for r in rules:
        item = {"id": r["id"], "title": r["title"], "schedule": r["schedule"], "allSubscriptionsOnly": r not in team_rules,
                "query": compile_rule(r, rules)}
        if r in team_rules and (team := compile_rule(r, team_rules)) != item["query"]:
            item["teamQuery"] = team
        out.append(item)
    return json.dumps(out, indent=2, ensure_ascii=False) + "\n"


def channels(config: str, names: list[str]) -> dict:
    """Deployment parameters: the all-subscriptions channel plus one per team in the RLS config (scripts/teams.yaml)."""
    import yaml
    sys.path.insert(0, str(HERE.parents[1] / "scripts"))
    import gen_rls
    plan = gen_rls.plan_from_config(yaml.safe_load(Path(config).read_text(encoding="utf-8")))
    teams = plan.teams
    if unknown := set(names) - {t["name"] for t in teams}:
        raise SystemExit(f"not in {config}: {', '.join(sorted(unknown))}")
    value = [{"id": "all", "name": "", "allSubscriptions": True, "scopeColumn": "SubAccountId", "scopes": []}]
    for t in teams:
        if not names or t["name"] in names:
            notify.scope_filter(t["subs"], plan.col)   # checks them
            value.append({"id": t["slug"].replace("_", "-"), "name": t["name"], "allSubscriptions": False,
                          "scopeColumn": plan.col, "scopes": t["subs"]})
    if len({c["id"] for c in value}) < len(value):
        raise SystemExit("a team can't be called 'all'")
    return {"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#", "contentVersion": "1.0.0.0",
            "parameters": {"channels": {"value": value}}}


if __name__ == "__main__":
    if sys.argv[1:2] == ["channels"] and len(sys.argv) > 2:
        found = channels(sys.argv[2], sys.argv[3:])
        (HERE / "channels.local.json").write_text(json.dumps(found, indent=2) + "\n", encoding="utf-8")
        for c in found["parameters"]["channels"]["value"]:
            print(c["id"], "-", "all subscriptions" if c["allSubscriptions"] else f"{len(c['scopes'])} by {c['scopeColumn']}")
    elif len(sys.argv) == 1:
        (HERE / "rules.json").write_text(build(), encoding="utf-8")
    else:
        raise SystemExit(__doc__)
