#!/usr/bin/env python3
"""Run alert rules (rules/*.json + *.kql) against a FinOps hub and turn the rows into channel messages.

    python notify.py --cluster https://<cluster>.<region>.kusto.windows.net                 # print messages only
    python notify.py --cluster ... --target discord --send                                  # post (DISCORD_WEBHOOK_URL)
    python notify.py --cluster ... --rule user-spike --set sensitivity=2                    # try another setting
    python notify.py --cluster ... --schedule weekly                                        # the weekly digest

Every rule returns the same columns (COLUMNS), so a new alert is two files and a new channel is one template.
Reads only. Nothing is posted without --send. Signs in with `az login`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import digest

RULES = Path(__file__).resolve().parent / "rules"
COLUMNS = {"Subject", "Day", "Current", "Baseline", "Currency", "BaselineLabel", "Drivers", "TrendDays", "TrendCosts"}
MAX_ITEMS = 5               # per Discord message; the rest become "+N more"
TEAMS_ITEMS = 4             # per section of a Teams card, so that three full sections stay under TEAMS_MAX_BYTES
DAILY_TITLE = "Unusual costs"
TEAMS_TREND_DAYS = 8        # up to the same weekday a week earlier; more bars make the card too long on a phone
TEAMS_MAX_BYTES = 28_000    # Teams Workflows webhook limit
ENV = {"discord": "DISCORD_WEBHOOK_URL", "teams": "TEAMS_WEBHOOK_URL"}


# ---- rules -------------------------------------------------------------------------------------------------------
def load_rules(folder: Path = RULES) -> list[dict]:
    rules = []
    for f in sorted(folder.glob("*.json")):
        rule = json.loads(f.read_text(encoding="utf-8"))
        files = rule.get("queryFiles", [f.with_suffix(".kql").name])
        rule["query"] = "".join((folder / name).read_text(encoding="utf-8") for name in files)
        rules.append(rule)
    return rules


SCOPES = {"SubAccountId": r"/subscriptions/[\w-]+", "x_ResourceGroupName": r"[\w.()-]+"}   # column -> what a value looks like


def scope_filter(values: list[str], column: str = "SubAccountId") -> str:
    """Limits a rule to one team's costs: same column and values as in the RLS config (scripts/teams.yaml)."""
    if column not in SCOPES:
        raise ValueError(f"teams can be split by {' or '.join(SCOPES)}, not {column}")
    if not values or not all(re.fullmatch(SCOPES[column], v, re.I) for v in values):
        raise ValueError("a team needs one or more subscriptions (/subscriptions/<id>) or resource group names")
    return f" | where tolower({column}) in (" + ", ".join(f"'{v.lower()}'" for v in values) + ")"


def render_query(rule: dict, overrides: dict | None = None, scope: str = "") -> str:
    """Parameters become leading `let`s. Numbers only, so a config value can't inject KQL.

    Rules read costs only through hubCosts(), so scope limits everything in them, including "what is normal for others".
    """
    if re.search(r"\bCosts(_v\w+)?\(", rule["query"]):
        raise ValueError(f"{rule['id']}: read costs with hubCosts(), so the rule can be limited to a team")
    if scope and "hubCosts()" not in rule["query"]:
        raise ValueError(f"{rule['id']}: can't be limited to a team")
    params = dict(rule["parameters"])
    for k, v in (overrides or {}).items():
        if k in params:
            params[k] = type(params[k])(v)
    lets = []
    for k, v in params.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not k.isidentifier():
            raise ValueError(f"{rule['id']}: parameter {k} must be a number")
        lets.append(f"let {k} = {v!r};" if isinstance(v, int) else f"let {k} = real({v!r});")
    lets.append(f"let hubCosts = () {{ Costs_v1_2(){scope} }};")
    return "\n".join(lets) + "\n" + rule["query"]


def run_query(cluster: str, database: str, kql: str, token: str | None, columns: set[str] = COLUMNS) -> list[dict]:
    req = urllib.request.Request(
        cluster.rstrip("/") + "/v1/rest/query", method="POST",
        data=json.dumps({"db": database, "csl": kql, "properties": {"Options": {"request_readonly": True}}}).encode(),
        headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            table = json.load(r)["Tables"][0]
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"ADX rejected the query: {exc.read().decode()[:800]}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Can't reach {cluster} (is the cluster running?): {exc.reason}") from exc
    names = [c["ColumnName"] for c in table["Columns"]]
    rows = [dict(zip(names, row)) for row in table["Rows"]]
    for row in rows:
        for k in ("Drivers", "TrendDays", "TrendCosts"):
            if isinstance(row.get(k), str):
                row[k] = json.loads(row[k]) if row[k] else []
    if missing := columns - set(names):
        raise SystemExit(f"rule must return {', '.join(sorted(missing))}")
    return rows


# ---- wording shared by every channel -----------------------------------------------------------------------------
def money(v: float, currency: str) -> str:
    return f"{v:,.2f} {currency}"


def describe(row: dict) -> dict:
    cur, base = row["Current"], row["Baseline"]
    change = f"{cur / base:.1f}x" if base >= 0.01 else "new"
    return {"subject": row["Subject"] or "(unnamed)", "change": change,
            "current_label": "Usage that day" if row["Currency"] == "DBU" else "Cost that day",
            "current": money(cur, row["Currency"]), "baseline": money(base, row["Currency"]),
            "baseline_label": row["BaselineLabel"],
            "drivers": [f"{d['name'] or 'Other'} +{money(d['increase'], row['Currency'])}" for d in row["Drivers"] or []],
            "trend": [(d[:10], round(c or 0, 2)) for d, c in zip(row["TrendDays"], row["TrendCosts"])]}


def sparkline(values: list[float]) -> str:
    top = max(values, default=0)
    return "".join("▁▂▃▄▅▆▇█"[max(0, min(7, int(v / top * 7.999)))] if top > 0 else "▁" for v in values)


def plain(text: str) -> str:
    """Names come from tags, so stop them being read as markdown or links."""
    return "".join("\\" + c if c in r"\`*_~|[]<>" else c for c in " ".join(str(text).split()))[:200]


# ---- templates ---------------------------------------------------------------------------------------------------
def discord(rule: dict, rows: list[dict], link: str | None = None) -> dict:
    embeds = []
    for row in rows[:MAX_ITEMS]:
        d = describe(row)
        fields = [{"name": d["current_label"], "value": d["current"], "inline": True},
                  {"name": d["baseline_label"], "value": d["baseline"], "inline": True},
                  {"name": "Change", "value": d["change"], "inline": True}]
        if d["drivers"]:
            fields.append({"name": "What went up", "value": "\n".join(plain(x) for x in d["drivers"])[:1000]})
        fields.append({"name": f"Last {len(d['trend'])} days", "value": f"`{sparkline([c for _, c in d['trend']])}`"})
        embeds.append({"title": plain(d["subject"]), "color": 0xD03B3B, "fields": fields,
                       "footer": {"text": f"{rule['id']} | {row['Day'][:10]} UTC"}, **({"url": link} if link else {})})
    more = f" (+{len(rows) - MAX_ITEMS} more)" if len(rows) > MAX_ITEMS else ""
    return {"content": f"**{rule['title']}**: {len(rows)} on {rows[0]['Day'][:10]}{more}", "embeds": embeds,
            "allowed_mentions": {"parse": []}}   # a tag value like "@everyone" must not ping anyone


def teams(found: list[tuple[dict, list[dict]]], link: str | None = None, title: str = DAILY_TITLE) -> dict:
    """One card for all daily rules, with a section for each rule that found something."""
    found = [(rule, rows) for rule, rows in found if rows]
    body = [{"type": "TextBlock", "size": "Large", "weight": "Bolder", "wrap": True, "text": title},
            {"type": "TextBlock", "isSubtle": True, "spacing": "None", "wrap": True, "text": f"{found[0][1][0]['Day'][:10]} (UTC)"}]
    for rule, rows in found:
        more = f", showing the {TEAMS_ITEMS} largest" if len(rows) > TEAMS_ITEMS else ""
        body.append({"type": "TextBlock", "weight": "Bolder", "separator": True, "spacing": "Large", "wrap": True,
                     "text": f"{rule['section']} ({len(rows)}{more})"})
        body += [teams_item(row) for row in rows[:TEAMS_ITEMS]]
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
            "msteams": {"width": "Full"}, "body": body}
    if link:
        card["actions"] = [{"type": "Action.OpenUrl", "title": "Open dashboard", "url": link}]
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}


def teams_item(row: dict) -> dict:
    d = describe(row)
    trend = d["trend"][-TEAMS_TREND_DAYS:]
    facts = [{"title": d["current_label"], "value": d["current"]}, {"title": d["baseline_label"], "value": d["baseline"]},
             {"title": "Change", "value": d["change"]}]
    if d["drivers"]:
        facts.append({"title": "What went up", "value": plain("; ".join(d["drivers"]))})
    return {"type": "Container", "separator": True, "spacing": "Medium", "items": [
        # not a TextBlock: Teams would turn an email address into a link. No markdown here, so nothing to escape.
        {"type": "RichTextBlock", "inlines": [{"type": "TextRun", "weight": "Bolder", "color": "Attention",
                                               "text": " ".join(d["subject"].split())[:200]}]},
        {"type": "FactSet", "facts": facts},
        # sideways bars with the amount beside each: the phone app cuts off the numbers on a chart's scale
        {"type": "Chart.HorizontalBar", "displayMode": "AbsoluteNoAxis", "title": f"Daily {'usage' if row['Currency'] == 'DBU' else 'cost'} ({row['Currency']})",
         "data": [{"x": x[5:], "y": y, "color": "categoricalBlue"} for x, y in trend[:-1]]
                 + [{"x": x[5:], "y": y, "color": "attention"} for x, y in trend[-1:]],   # the unusual day
         # clients that can't draw charts show this instead
         "fallback": {"type": "TextBlock", "fontType": "Monospace", "text": sparkline([c for _, c in trend])}}]}


TEMPLATES = {"discord": discord, "teams": teams}


def post(url: str, message: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(message).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "finops-notify"})
    try:
        urllib.request.urlopen(req, timeout=30).close()
    except urllib.error.HTTPError as exc:   # never print the URL: it is the secret
        raise SystemExit(f"channel rejected the message: HTTP {exc.code} {exc.read().decode()[:300]}") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"can't reach the channel: {exc.reason}") from None


def week_alerts(rules: list[dict], lag: int, query) -> list[dict]:
    """What the enabled daily rules would have reported on each of the digest's 7 days, newest first."""
    return [row for back in range(7) for r in rules if r["enabled"] and r["schedule"] == "daily"
            for row in query(r, {"lagDays": lag + back}, COLUMNS)]


def digest_messages(rule: dict, rules: list[dict], overrides: dict, target: str, link: str | None, query) -> list[dict]:
    lag = int(overrides.get("lagDays", rule["parameters"]["lagDays"]))
    end = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=lag)
    rows = query(rule, overrides, digest.COLUMNS)
    digests = digest.summarize(rows, week_alerts(rules, lag, query) if rows else [], end)
    return digest.TEMPLATES[target](rule, digests, money, plain, sparkline, link)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cluster", default=os.environ.get("ADX_CLUSTER_URI"))
    ap.add_argument("--database", default=os.environ.get("ADX_DATABASE", "Hub"))
    ap.add_argument("--rule", action="append", help="rule id (default: all enabled ones for --schedule)")
    ap.add_argument("--schedule", choices=("daily", "weekly"), default="daily")
    ap.add_argument("--set", action="append", default=[], metavar="NAME=NUMBER", help="override a rule parameter")
    ap.add_argument("--target", choices=TEMPLATES, default="discord")
    ap.add_argument("--link", help="dashboard URL to link to")
    ap.add_argument("--send", action="store_true", help="post to the channel (default: print only)")
    ap.add_argument("--no-auth", action="store_true", help="local Kusto emulator")
    a = ap.parse_args(argv)
    if not a.cluster:
        ap.error("--cluster or ADX_CLUSTER_URI is required")
    url = os.environ.get(ENV[a.target])
    if a.send and not url:
        ap.error(f"--send needs {ENV[a.target]}")
    rules = load_rules()
    if unknown := set(a.rule or []) - {r["id"] for r in rules}:
        ap.error(f"unknown rule: {', '.join(unknown)}")
    chosen = [r for r in rules if (r["id"] in a.rule if a.rule else r["enabled"] and r["schedule"] == a.schedule)]
    overrides = dict(s.split("=", 1) for s in a.set)
    if unused := set(overrides) - {p for r in chosen for p in r["parameters"]}:
        ap.error(f"unknown parameter: {', '.join(unused)}")
    token = None
    if not a.no_auth:
        done = subprocess.run(["az", "account", "get-access-token", "--resource", a.cluster, "--query", "accessToken",
                               "-o", "tsv"], capture_output=True, text=True)
        if done.returncode:
            raise SystemExit(f"az login needed: {done.stderr.strip()[:300]}")
        token = done.stdout.strip()

    def query(rule, params, columns):
        return run_query(a.cluster, a.database, render_query(rule, params), token, columns)

    if a.target == "teams" and (daily := [r for r in chosen if r.get("kind") != "digest"]):   # one card for all of them
        found = [(r, query(r, overrides, COLUMNS)) for r in daily]
        print(", ".join(f"{r['id']}: {len(rows)}" for r, rows in found), file=sys.stderr)
        if any(rows for _, rows in found):
            post(url, teams(found, a.link)) if a.send else print(json.dumps(teams(found, a.link), indent=2, ensure_ascii=False))
        chosen = [r for r in chosen if r not in daily]
    for rule in chosen:
        if rule.get("kind") == "digest":
            for message in digest_messages(rule, rules, overrides, a.target, a.link, query):
                post(url, message) if a.send else print(json.dumps(message, indent=2, ensure_ascii=False))
            continue
        rows = query(rule, overrides, COLUMNS)
        print(f"{rule['id']}: {len(rows)} alert(s)", file=sys.stderr)
        if rows:
            message = TEMPLATES[a.target](rule, rows, a.link)
            post(url, message) if a.send else print(json.dumps(message, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
