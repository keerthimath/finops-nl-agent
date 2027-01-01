#!/usr/bin/env python3
"""Turn the enabled rules into two self-contained KQL queries for Data Factory, daily and weekly (pipeline/queries.json).

    python pipeline/build.py          # run after changing anything in rules/, then redeploy pipeline/main.bicep
    python pipeline/build.py channels ../scripts/teams.yaml [team ...]     # one channel per RLS team (notifications.local.json)
    python pipeline/build.py destination <channel id> <channel link> <files link>     # where the shared Teams workflow delivers to

Each query returns one row, the Teams message for one channel (column Message = the JSON to post), or no row when there is
nothing to say. Which channel it is for comes from CHANNEL, filled in by the pipeline: see rules/lib/channel.kql.
"""
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import notify  # noqa: E402

CHANNEL, LINK = "__CHANNEL__", "__DASHBOARD_LINK__"   # filled in by the pipeline for each channel, and by main.bicep
REPORT_ITEMS = 15   # rows per section in the report file; the card shows the rule's topItems
SCOPE = (" | where allCosts or (isnotempty(SubAccountId) and scopeColumn == 'SubAccountId' and tolower(SubAccountId) in (scopes))"
         " or (isnotempty(x_ResourceGroupName) and scopeColumn == 'x_ResourceGroupName' and tolower(x_ResourceGroupName) in (scopes))")


def channel(name="", all_costs=False, column="", scopes=(), report=False, date="") -> str:
    """What the pipeline puts in place of CHANNEL (the same list as in main.bicep)."""
    return json.dumps([name, all_costs, column, list(scopes), report, date])


def lib(name: str) -> str:
    return (notify.RULES / "lib" / name).read_text(encoding="utf-8")


def function(rule: dict) -> str:
    """The rule as a KQL function of lagDays, so the digest can replay the daily rules for each day of the week."""
    rule = {**rule, "parameters": {k: v for k, v in rule["parameters"].items() if k != "lagDays"}}
    query = notify.render_query(rule, scope=SCOPE if "hubCosts()" in rule["query"] else "").rstrip()
    return f"let {rule['id'].replace('-', '_')} = (lagDays:long) {{\n{query}\n}};\n"


def calls(daily: list[dict], days: range) -> str:
    """Every daily rule's rows for the given days back. Rules that can't be limited to a team run for the all channel only."""
    return "union\n    " + ",\n    ".join(
        f"({r['id'].replace('-', '_')}(lag + {back}){' | where allCosts' if r.get('allSubscriptionsOnly') else ''} | extend RuleNo = {i})"
        for i, r in enumerate(daily) for back in days)


def once(name: str, query: str, columns: dict[str, str]) -> str:
    """let <name> = the query's rows, calculated once. With materialize() alone, the engine plans the whole query again at each place
    that uses it, which made the digest about three times slower. Strings get a prefix on the way: a name like 2026-01-01 would
    come back as a date."""
    packed = ", ".join(f"'{c}', " + (f"strcat('_', {c})" if t == "string" else c) for c, t in columns.items())
    read = ", ".join(f"{c} = " + (f"substring(tostring(Row.{c}), 1)" if t == "string" else f"to{t}(Row.{c})") for c, t in columns.items())
    return (f"let {name}Rows = toscalar({query}\n    | summarize make_list(bag_pack({packed})));\n"
            f"let {name} = materialize(print Rows = {name}Rows | mv-expand Row = Rows | where isnotnull(Row)\n    | project {read});\n")


def compile_schedule(schedule: str, rules: list[dict], lag: int | None = None) -> str:
    daily = [r for r in rules if r["enabled"] and r["schedule"] == "daily"]
    weekly = [r for r in rules if r["enabled"] and r["schedule"] == "weekly"]
    lags = {r["parameters"]["lagDays"] for r in daily + weekly}
    if len(lags) != 1 or len(weekly) > 1:
        raise SystemExit("the rules need the same lagDays, and there can be one weekly digest")
    title = notify.DAILY_TITLE if schedule == "daily" else weekly[0]["title"]
    kql = (f"let channel = dynamic({CHANNEL});\nlet defaultLag = {lags.pop() if lag is None else lag};\n" + lib("channel.kql")
           + f"let ruleTitle = strcat({json.dumps(title)}, iff(isempty(channelName), '', strcat(': ', channelName)));\nlet link = '{LINK}';\n"
           + lib("teams.kql") + "".join(map(function, daily)))
    if schedule == "daily":
        sections = ", ".join(f"{i}, {json.dumps(r['section'])}" for i, r in enumerate(daily))
        kql += (lib("no-data.kql") + f"let alertSections = datatable(RuleNo:long, Section:string) [{sections}];\nlet maxItems = {notify.TEAMS_ITEMS};\n"
                + calls(daily, range(1)) + "\n" + lib("teams-alerts.kql")
                + ("| union (noData(lag))\n" if any("hubCosts()" in r["query"] for r in daily) else ""))
    else:
        rule = weekly[0]
        name = rule["id"].replace("-", "_")
        kql += (function({**rule, "parameters": {**rule["parameters"], "topItems": REPORT_ITEMS}})
                + once("reportItems", f"{name}(lag)", {"Section": "string", "Name": "string", "Current": "double", "Previous": "double", "Currency": "string", "Day": "datetime"})
                + "let items = materialize(reportItems\n    | order by Section asc, Currency asc, iff(Section in ('up', 'down'), abs(Current - Previous), Current) desc, Name asc\n"
                + "    | extend Rank = row_number(1, prev(Section) != Section or prev(Currency) != Currency)\n"
                + f"    | where Rank <= {rule['parameters']['topItems']} or Section == 'day' | project-away Rank);\n"
                + once("weekAlerts", calls(daily, range(7)), {"Subject": "string", "Day": "datetime", "Current": "double", "Baseline": "double", "Currency": "string", "RuleNo": "long"})
                + lib("report.kql") + lib("teams-digest.kql"))
    return "\n".join(line for line in kql.splitlines() if not line.lstrip().startswith("//")) + "\n"


def build() -> str:
    rules = notify.load_rules()
    return json.dumps({s: compile_schedule(s, rules) for s in ("daily", "weekly")}, indent=2, ensure_ascii=False) + "\n"


def channels(config: str, names: list[str], current: dict | None = None) -> dict:
    """config/notifications.json: the all-costs channel plus one per team in the RLS config (scripts/teams.yaml).

    Keeps the webhook URLs, destinations and saveReport settings of the current file.
    """
    import yaml
    sys.path.insert(0, str(HERE.parents[1] / "scripts"))
    import gen_rls
    plan = gen_rls.plan_from_config(yaml.safe_load(Path(config).read_text(encoding="utf-8")))
    if unknown := set(names) - {t["name"] for t in plan.teams}:
        raise SystemExit(f"not in {config}: {', '.join(sorted(unknown))}")
    found = [{"id": "all", "name": "", "allCosts": True, "saveReport": False}]
    for t in plan.teams:
        if not names or t["name"] in names:
            notify.scope_filter(t["subs"], plan.col)   # checks them
            found.append({"id": t["slug"].replace("_", "-"), "name": t["name"], "allCosts": False, "scopeColumn": plan.col,
                          "scopes": t["subs"], "saveReport": False})
    if len({c["id"] for c in found}) < len(found):
        raise SystemExit("a team can't be called 'all'")
    before = {c["id"]: c for c in (current or {}).get("channels", [])}
    for c in found:
        c["saveReport"] = before.get(c["id"], {}).get("saveReport", False)
        if before.get(c["id"], {}).get("destination"):
            c["destination"] = before[c["id"]]["destination"]
    urls = (current or {}).get("webhooks", {})
    return {"channels": found, "webhooks": {c["id"]: urls.get(c["id"], "") for c in found}}


def destination(channel_link: str, files_link: str) -> dict:
    """Where the shared Teams workflow delivers to, from two links people can copy: the channel's (Copy link) and its Files tab's
    (Open in SharePoint, then the address in the browser)."""
    link, files = urlsplit(channel_link.strip()), urlsplit(files_link.strip())
    parts = link.path.split("/")
    team = parse_qs(link.query).get("groupId", [""])[0]
    if parts[1:3] != ["l", "channel"] or len(parts) < 4 or not unquote(parts[3]).startswith("19:") or not team:
        raise SystemExit("the first link isn't a channel link: in Teams, ... next to the channel, Copy link")
    path = unquote(files.path)
    if not (files.hostname or "").endswith(".sharepoint.com") or "/Forms/" not in path or path.split("/")[1] not in ("sites", "teams"):
        raise SystemExit("the second link isn't the address of the channel's files: Files tab, ..., Open in SharePoint, then copy the browser's address")
    site = "/".join(path.split("/")[:3])
    query = parse_qs(files.query)
    folder = (query.get("id") or query.get("RootFolder") or [path.split("/Forms/")[0]])[0].rstrip("/")
    if not folder.startswith(site + "/"):
        raise SystemExit("the folder in the second link isn't in its site")
    return {"teamId": team, "channelId": unquote(parts[3]), "site": f"https://{files.hostname}{site}", "folder": folder[len(site):]}


if __name__ == "__main__":
    if sys.argv[1:2] == ["channels"] and len(sys.argv) > 2:
        file = HERE / "notifications.local.json"
        result = channels(sys.argv[2], sys.argv[3:], json.loads(file.read_text(encoding="utf-8")) if file.exists() else None)
        file.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        for c in result["channels"]:
            print(c["id"], "-", "all costs" if c["allCosts"] else f"{len(c['scopes'])} by {c['scopeColumn']}",
                  "-> shared workflow" if c.get("destination") else "" if result["webhooks"][c["id"]] else "(no webhook URL or destination yet)")
    elif sys.argv[1:2] == ["destination"] and len(sys.argv) == 5:
        file = HERE / "notifications.local.json"
        result = json.loads(file.read_text(encoding="utf-8"))
        found = [c for c in result["channels"] if c["id"] == sys.argv[2] and c["id"] != "all"]
        if not found:
            raise SystemExit(f"no team channel {sys.argv[2]} in {file.name}")
        found[0]["destination"] = destination(*sys.argv[3:])
        file.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(found[0]["destination"], indent=2) + "\nCheck the folder: it must be the one the channel's Files tab shows.")
    elif len(sys.argv) == 1:
        (HERE / "queries.json").write_text(build(), encoding="utf-8")
    else:
        raise SystemExit(__doc__)
