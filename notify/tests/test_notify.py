"""Rules run on a real Kusto engine (the local emulator) with made-up costs; templates and posting run without it.

    docker run -d -e ACCEPT_EULA=Y -m 6g -p 127.0.0.1:8080:8080 mcr.microsoft.com/azuredataexplorer/kustainer-linux
    python -m unittest discover -s tests -v
"""
import datetime as dt
import http.server
import json
import os
import random
import sys
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "pipeline")]
import build  # noqa: E402
import digest  # noqa: E402
import notify  # noqa: E402

EMULATOR = os.environ.get("KUSTO_EMULATOR", "http://127.0.0.1:8080")
DB = "NetDefaultDB"
DAY = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=2)


RESOURCE_GROUPS = {"sub-spike": "RG-Spike", "sub-flat": "rg-flat", "users": "rg-users"}   # by subscription


def mgmt(csl, db=DB):
    req = urllib.request.Request(EMULATOR + "/v1/rest/mgmt", data=json.dumps({"db": db, "csl": csl}).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=60))


def emulator_up():
    try:
        mgmt(".show version")
        return True
    except OSError:
        return False


def fake_costs():
    """(day offset from the evaluated day, subscription, tags, service, cost, currency)"""
    rnd, rows = random.Random(7), []
    for off in range(-60, 2):   # +1 = a partial newer day that must be ignored
        weekday = (DAY + dt.timedelta(days=off)).weekday()
        noise = lambda c: round(c * rnd.uniform(0.95, 1.05), 4)
        last = off == 0
        add = lambda sub, tags, svc, cost, cur="USD": rows.append((off, sub, tags, svc, cost, cur))
        # users
        add("users", {"Creator": "steady@example.com"}, "Virtual Machines", noise(120))        # high but normal
        add("users", {"Creator": "Spike@example.com"}, "Azure Databricks", noise(210 if last else 30))
        add("users", {"creator": "spike@example.com"}, "Storage", noise(5))                    # same user, other case
        add("users", {"Creator": "ten@example.com"}, "Storage", 50.0 if last else noise(10))   # the $10 -> $50 case
        add("users", {"OWNER": "owner@example.com", "env": "x"}, "Storage", 60.0 if last else noise(10))
        add("users", {"Creator": "swings@example.com"}, "Storage", 50.0 if last else [8, 10, 12, 45, 52][off % 5])
        add("users", {"Creator": "pennies@example.com"}, "Storage", 0.5 if last else 0.05)     # 10x, but pennies
        if last or off % 7 == 0:
            add("users", {"Creator": "weekly@example.com"}, "Storage", noise(40))              # a weekly job, on its day
        if last:
            add("users", {"Creator": "new@example.com"}, "Azure OpenAI", 300.0)                # no history, above peers
            add("users", {"Creator": "newsmall@example.com"}, "Storage", 20.0)                 # no history, ordinary
        if -2 <= off <= 0:
            add("users", {"Creator": "recent@example.com"}, "Storage", 300.0)                  # new, already reported
        if off == 1:
            add("users", {"Creator": "late@example.com"}, "Storage", 999.0)                    # incomplete day
        add("users", {"Creator": "euro@example.com"}, "Storage", noise(100 if last else 10), "EUR")
        # subscriptions
        add("sub-flat", {}, "Storage", noise(100))
        add("sub-spike", None, "Storage", noise(60))
        add("sub-spike", {"env": "prod"}, "Virtual Machines", noise(150 if last else 40))
        add("sub-weekly", {}, "Virtual Machines", noise(200 if weekday < 5 else 60))           # weekday pattern
        add("sub-growing", {}, "Virtual Machines", noise(50 + (off + 60)))                     # steady growth
        add("sub-tiny", {}, "Storage", 4.0 if last else noise(0.5))                            # not worth a message
        add("sub-drop", {}, "Storage", noise(10 if last else 100))
    return rows


@unittest.skipUnless(emulator_up(), "Kusto emulator not running")
class RuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mgmt(".drop table FakeCosts ifexists")
        mgmt(".create table FakeCosts (ChargePeriodStart:datetime, SubAccountId:string, SubAccountName:string, Tags:dynamic, x_ResourceGroupName:string, ResourceName:string,"
             " ServiceName:string, ChargeCategory:string, EffectiveCost:real, BillingCurrency:string)")
        lines = [json.dumps({"ChargePeriodStart": (DAY + dt.timedelta(days=o)).isoformat(), "SubAccountId": "/subscriptions/" + s,
                             "SubAccountName": s, "Tags": t, "x_ResourceGroupName": RESOURCE_GROUPS.get(s, ""), "ResourceName": f"{s}-{v}", "ServiceName": v, "ChargeCategory": "Usage", "EffectiveCost": c,
                             "BillingCurrency": u}) for o, s, t, v, c, u in fake_costs()]
        mgmt(".ingest inline into table FakeCosts with (format=multijson) <|\n" + "\n".join(lines))
        mgmt(".create-or-alter function Costs_v1_2() { FakeCosts }")
        cls.rules = {r["id"]: r for r in notify.load_rules()}

        if not any(r[0] == "Ingestion" for r in mgmt(".show databases")["Tables"][0]["Rows"]):
            mgmt(".create database Ingestion volatile")
        mgmt(".drop table DatabricksSystemTableFull ifexists", "Ingestion")
        mgmt(".create table DatabricksSystemTableFull (usage_start_time:datetime, usage_date:datetime, usage_quantity:decimal,"
             " usage_unit:string, billing_origin_product:string, identity_metadata:dynamic)", "Ingestion")
        usage = [(o, who, unit, 100 if who == "Heavy@example.com" and o == 0 else 20) for o in range(-30, 1)
                 for who, unit in (("Heavy@example.com", "DBU"), ("even@example.com", "DBU"), (None, "DBU"))]
        usage.append((0, "even@example.com", "GB", 5000))   # not DBUs
        mgmt(".ingest inline into table DatabricksSystemTableFull with (format=multijson) <|\n" + "\n".join(json.dumps({
            "usage_start_time": (DAY + dt.timedelta(days=o, hours=5)).isoformat(), "usage_quantity": n, "usage_unit": unit,
            "billing_origin_product": "JOBS", "identity_metadata": {"run_as": who}}) for o, who, unit, n in usage), "Ingestion")

    def query(self, rule, params, columns=notify.COLUMNS):
        return notify.run_query(EMULATOR, DB, notify.render_query(rule, params), None, columns)

    def run_rule(self, name, **params):
        return self.query(self.rules[name], params)

    def test_databricks_run_as(self):
        rows = self.run_rule("databricks-run-as-spike")
        self.assertEqual([(r["Subject"], r["Current"], r["Baseline"], r["Currency"]) for r in rows],
                         [("heavy@example.com", 100, 20, "DBU")])
        self.assertEqual(notify.describe(rows[0])["current_label"], "Usage that day")

    def test_weekly_digest(self):
        rule = self.rules["weekly-digest"]
        rows = self.query(rule, {}, digest.COLUMNS)
        expected = {w: sum(c for o, *_, c, cur in fake_costs() if cur == "USD" and -6 - 7 * w <= o <= -7 * w) for w in (0, 1)}
        total = next(r for r in rows if r["Section"] == "total" and r["Currency"] == "USD")
        self.assertAlmostEqual(total["Current"], expected[0], delta=0.1)
        self.assertAlmostEqual(total["Previous"], expected[1], delta=0.1)
        self.assertAlmostEqual(sum(r["Current"] for r in rows if r["Section"] == "day" and r["Currency"] == "USD"),
                               total["Current"], delta=0.1)
        self.assertEqual(sum(r["Section"] == "service" and r["Currency"] == "USD" for r in rows), 4)
        down = next(r for r in rows if r["Section"] == "down")
        self.assertEqual(down["Name"], "sub-drop-Storage")   # no "(no resource group)" suffix
        for target in ("discord", "teams"):
            messages = notify.digest_messages(rule, list(self.rules.values()), {}, target, None, self.query)
            self.assertEqual(len(messages), 2)   # USD and EUR are never added up
            self.assertIn("ten@example.com", json.dumps(messages[0]))   # the week's alerts are listed
            self.assertLessEqual(max(len(json.dumps(m).encode()) for m in messages), notify.TEAMS_MAX_BYTES)

    def test_weekly_digest_without_data(self):
        messages = notify.digest_messages(self.rules["weekly-digest"], [], {"lagDays": 900}, "discord", None, self.query)
        self.assertIn("No cost data", messages[0]["embeds"][0]["description"])

    def kql_messages(self, rule, rules=(), lag=None, scope="", channel="", report="false"):
        kql = build.compile_rule(rule, list(rules), lag).replace(build.LINK, "https://example.com/d")
        kql = kql.replace(build.SCOPE, scope).replace(build.CHANNEL, channel).replace(build.REPORT, report)
        return [json.loads(r["Message"]) for r in notify.run_query(EMULATOR, DB, kql, None, {"Message"})]

    def test_pipeline_queries_build_the_same_cards(self):
        """Data Factory runs KQL only, so the Teams layout exists twice: both must give the same card."""
        rules, link = list(self.rules.values()), "https://example.com/d"
        for rule in rules:
            with self.subTest(rule["id"]):
                want = (notify.digest_messages(rule, rules, {}, "teams", link, self.query) if rule.get("kind")
                        else [notify.teams(rule, self.query(rule, {}), link)])
                self.assertEqual(self.kql_messages(rule, rules), want)
        self.assertEqual(self.kql_messages(self.rules["user-spike"], scope=notify.scope_filter(["/subscriptions/none"])), [])   # nothing to report: no message
        digest_rule = self.rules["weekly-digest"]
        self.assertEqual(self.kql_messages(digest_rule, rules, 900),
                         notify.digest_messages(digest_rule, rules, {"lagDays": 900}, "teams", link, self.query))

    def test_team_channel_shows_only_its_subscriptions(self):
        team = ["/subscriptions/Sub-Spike", "/subscriptions/sub-flat"]
        scope = notify.scope_filter(team)
        rules = [r for r in self.rules.values() if r["enabled"]]
        scoped = lambda rule, params, columns=notify.COLUMNS: notify.run_query(EMULATOR, DB, notify.render_query(rule, params, scope), None, columns)
        for rule in rules:
            with self.subTest(rule["id"]):
                got = self.kql_messages(rule, rules, scope=scope, channel=": Team A")
                titled = {**rule, "title": rule["title"] + ": Team A"}
                link = "https://example.com/d"
                want = (notify.digest_messages(titled, rules, {}, "teams", link, scoped) if rule.get("kind")
                        else [notify.teams(titled, scoped(rule, {}), link)])
                self.assertEqual(got, want)
                text = json.dumps(got)
                self.assertIn("sub-spike" if rule["id"] != "user-spike" else "rg-spike", text)
                for other in ("example.com\"", "users", "sub-drop", "sub-growing", "sub-weekly", "EUR"):
                    self.assertNotIn(other, text)
        # the digest's total is that of the team's subscriptions
        total = next(r for r in scoped(self.rules["weekly-digest"], {}, digest.COLUMNS) if r["Section"] == "total")
        self.assertAlmostEqual(total["Current"], sum(c for o, s, *_, c, _ in fake_costs() if s in ("sub-spike", "sub-flat") and -6 <= o <= 0), delta=0.1)
        # someone new is compared with their own team only: 20 a day is ordinary among all users, not among small ones
        nobody = notify.scope_filter(["/subscriptions/none"])
        self.assertEqual(self.kql_messages(self.rules["user-spike"], scope=nobody), [])
        with self.assertRaises(SystemExit):   # scope left out: no query, rather than everyone's costs
            notify.run_query(EMULATOR, DB, build.compile_rule(self.rules["user-spike"], []), None, {"Message"})

    def test_team_split_by_resource_group(self):
        scope = notify.scope_filter(["rg-SPIKE"], "x_ResourceGroupName")
        for name in ("user-spike", "cost-anomaly", "weekly-digest"):
            text = json.dumps(self.kql_messages(self.rules[name], [r for r in self.rules.values() if r["enabled"]], scope=scope))
            self.assertIn("spike", text)
            for other in ("rg-flat", "rg-users", "sub-flat", "sub-drop", "EUR"):
                self.assertNotIn(other, text)

    def test_report(self):
        sys.path.insert(0, str(Path(build.__file__).resolve().parents[1] / "samples"))
        import report_sample as sample
        get = lambda **kw: notify.run_query(EMULATOR, DB, sample.query(**kw), None, {"Name", "Html"})
        evil = '<script>alert(1)</script>"&'
        rows = [("total", "Total", 30.0, 10.0), ("day", "2026-10-15", 30.0, 10.0), ("user", evil, 10.0, 10.0), ("up", evil, 30.0, 10.0)]
        (found,) = get(rows=rows, alerts=[("2026-10-15", 1, evil, 30.0, 10.0)], title="Digest: a/b " + evil)
        self.assertNotIn("<script", found["Html"])
        self.assertEqual(found["Html"].count("&lt;script&gt;alert(1)&lt;/script&gt;&quot;&amp;"), 5)
        self.assertNotRegex(found["Name"], r'[\\/:*?"<>|#%&]')
        self.assertIn("only 1 of 7 days", found["Html"])
        self.assertIn(">20.00<", found["Html"])   # untagged = total - listed users
        self.assertEqual(get(rows=[], alerts=[]), [])   # no data: no file; the message says why

    def test_digest_carries_the_report(self):
        rules, rule = [r for r in self.rules.values() if r["enabled"]], self.rules["weekly-digest"]
        for scope in ("", notify.scope_filter(["/subscriptions/sub-spike", "/subscriptions/sub-flat"])):
            cards = self.kql_messages(rule, rules, scope=scope)
            found = self.kql_messages(rule, rules, scope=scope, report="true")
            reports = [m.pop("report") for m in found]
            self.assertEqual(found, cards)   # the card itself doesn't change
            self.assertEqual(len({r["name"] for r in reports}), len(cards))
            self.assertIn("sub-spike", reports[0]["html"])
            if scope:
                for other in ("example.com", "rg-users", "sub-drop", "sub-growing", "sub-weekly", "EUR"):
                    self.assertNotIn(other, reports[0]["html"])
            else:
                self.assertIn("newsmall@example.com", reports[0]["html"])   # beyond the card's top 5
        self.assertNotIn("report", self.kql_messages(rule, rules, 900, report="true")[0])   # no data: no file

    def test_missing_data_is_reported(self):
        scope = notify.scope_filter(["/subscriptions/sub-flat"])
        for name in ("user-spike", "cost-anomaly"):
            for limit in ("", scope):
                got = self.kql_messages(self.rules[name], lag=500, scope=limit, channel=": Team A")
                self.assertEqual(len(got), 1)
                self.assertIn("Could not check: " + self.rules[name]["title"] + ": Team A", json.dumps(got))

    def test_pipeline_cards_with_awkward_rows(self):
        rows = [row(f"@every|one [x](http://evil) `{i}`  \\ " + "n" * 500, Current=1234567.891 - i) for i in range(12)]
        rows += [row("", Current=2.0, Baseline=0.0, Drivers=[], TrendCosts=[0.0] * 14 + [-3.0]),
                 row("quote\" ' é", Current=1.5, Currency="DBU", Drivers=[{"name": "", "increase": 1000.0}])]
        fake = lambda rows, columns, **kw: {"id": "fake", "title": "It's \"fake\"", "schedule": "daily", "enabled": True, "parameters": {"lagDays": 2}, **kw,
            "query": "print R = parse_json(" + json.dumps(json.dumps(rows)) + ")\n| mv-expand R\n| project " + ", ".join(
                f"{c} = " + (t if "(" in t else f"{t}(R.{c})") for c, t in columns.items())}
        types = {"Subject": "tostring", "Day": "todatetime", "Current": "toreal", "Baseline": "toreal", "Currency": "tostring",
                 "BaselineLabel": "tostring", "Drivers": "todynamic", "TrendDays": "todynamic", "TrendCosts": "todynamic"}
        for part in (rows, rows[-2:], rows[-1:]):
            rule = fake(part, types)
            messages = self.kql_messages(rule)
            self.assertEqual(messages, [notify.teams(rule, sorted(part, key=lambda r: r["Baseline"] - r["Current"]), "https://example.com/d")])
            self.assertLessEqual(len(json.dumps(messages[0]).encode()), notify.TEAMS_MAX_BYTES)
        # digest: one day of data only, long names, a leftover to add up, and more alerts than fit
        day = DAY.date().isoformat()
        item = lambda s, n, c, p: {"Section": s, "Name": n, "Current": c, "Previous": p, "Currency": "USD", "Day": day}
        items = [item("total", "Total", 1000.0, 1040.0), item("day", day, 1000.0, 1040.0)]
        items += [item(s, f"{i} [b] " + "n" * 400, 10.0 - i, 10.0 - i / 2) for s in ("service", "user", "down") for i in range(5)]
        # parse_json reads a date-like name as a datetime, so turn it back into the text the real query returns
        rule = fake(items, {"Section": "tostring", "Name": "replace_string(tostring(R.Name), 'T00:00:00.0000000Z', '')", "Current": "toreal", "Previous": "toreal", "Currency": "tostring", "Day": "todatetime"},
                    id="fake-digest", kind="digest", schedule="weekly", parameters={"lagDays": 2, "topItems": 5})
        items.sort(key=lambda i: -abs(i["Current"] - i["Previous"]) if i["Section"] == "down" else -i["Current"])
        alerts = fake(rows, types)
        week = sorted(rows, key=lambda r: r["Baseline"] - r["Current"]) * 7
        want = digest.teams(rule, digest.summarize(items, week, DAY.date()), notify.money, notify.plain, notify.sparkline, "https://example.com/d")
        got = self.kql_messages(rule, [alerts])
        # the fake alerts carry the same date on all 7 replays, so only the order between equal days differs
        rows_of = lambda m: [b for b in m["attachments"][0]["content"]["body"] if b["type"] == "Table"].pop()["rows"]
        self.assertEqual(len(rows_of(got[0])), 9)
        rows_of(got[0])[:] = rows_of(want[0])[:] = []
        self.assertEqual(got, want)

    def test_user_spike(self):
        rows = {r["Subject"]: r for r in self.run_rule("user-spike")}
        self.assertEqual(set(rows), {"ten@example.com", "spike@example.com", "new@example.com", "euro@example.com",
                                     "owner@example.com", "Resource group rg-spike"})   # untagged: by resource group
        r = rows["spike@example.com"]
        self.assertAlmostEqual(r["Current"], 215, delta=12)
        self.assertAlmostEqual(r["Baseline"], 35, delta=3)
        self.assertEqual(r["Drivers"][0]["name"], "Azure Databricks")
        self.assertAlmostEqual(r["Drivers"][0]["increase"], 180, delta=12)
        self.assertEqual((len(r["TrendDays"]), r["TrendDays"][-1][:10]), (15, DAY.date().isoformat()))
        self.assertEqual((rows["new@example.com"]["Baseline"], rows["euro@example.com"]["Currency"]), (0, "EUR"))
        self.assertAlmostEqual(rows["ten@example.com"]["Baseline"], 10, delta=0.5)

    def test_user_spike_settings(self):
        self.assertNotIn("ten@example.com", {r["Subject"] for r in self.run_rule("user-spike", sensitivity="6")})
        self.assertIn("pennies@example.com", {r["Subject"] for r in self.run_rule("user-spike", minIncrease="0.1")})

    def test_cost_anomaly(self):
        rows = self.run_rule("cost-anomaly")
        # "users" really does jump that day: its users' spikes add up. Flat, weekly, growing, tiny and drop stay quiet.
        self.assertEqual({r["Subject"] for r in rows}, {"sub-spike", "users"})
        r = next(r for r in rows if r["Subject"] == "sub-spike")
        self.assertAlmostEqual(r["Baseline"], 100, delta=10)
        self.assertEqual(r["Drivers"][0]["name"], "Virtual Machines")
        self.assertEqual((len(r["TrendDays"]), r["TrendDays"][-1][:10]), (15, DAY.date().isoformat()))


def row(subject="a@example.com", **kw):
    return {"Subject": subject, "Day": "2026-12-29T00:00:00Z", "Current": 215.0, "Baseline": 35.0, "Currency": "USD",
            "BaselineLabel": "14-day average", "Drivers": [{"name": "Storage", "increase": 180.0}],
            "TrendDays": [f"2026-12-{d:02}T00:00:00Z" for d in range(15, 30)], "TrendCosts": [35.0] * 14 + [215.0], **kw}


class MessageTests(unittest.TestCase):
    rule = {"id": "r", "title": "User cost spike", "query": "x", "parameters": {"n": 1}}

    def test_new_subject_has_no_ratio(self):
        self.assertEqual(notify.describe(row(Baseline=0))["change"], "new")
        self.assertEqual(notify.describe(row())["change"], "6.1x")

    def test_discord_limits_and_mentions(self):
        m = notify.discord(self.rule, [row("@everyone [x](http://evil) " + "n" * 500)] * 12)
        self.assertEqual((len(m["embeds"]), m["allowed_mentions"]), (5, {"parse": []}))
        self.assertIn("+7 more", m["content"])
        self.assertNotIn("[x](", m["embeds"][0]["title"])
        self.assertLessEqual(len(m["embeds"][0]["title"]), 256)
        self.assertLessEqual(sum(len(e["title"]) + len(e["footer"]["text"]) + sum(len(f["name"]) + len(f["value"]) for f in e["fields"])
                                 for e in m["embeds"]), 6000)

    def test_teams_stays_under_the_size_limit(self):
        long = row("n" * 500, TrendDays=[f"2026-12-{d % 28 + 1:02}T00:00:00Z" for d in range(300)], TrendCosts=[1.0] * 300)
        m = notify.teams(self.rule, [long] * 9)
        self.assertLessEqual(len(json.dumps(m).encode()), notify.TEAMS_MAX_BYTES)
        charts = [i for b in m["attachments"][0]["content"]["body"] for i in b.get("items", []) if i["type"].startswith("Chart")]
        self.assertTrue(charts and all("fallback" in c for c in charts))
        self.assertEqual((charts[0]["displayMode"], len(charts[0]["data"]), charts[0]["data"][-1]["color"]), ("AbsoluteNoAxis", 8, "attention"))

    def test_digest_limits_and_gaps(self):
        day = "2026-12-29T00:00:00Z"
        item = lambda s, n, c, p: {"Section": s, "Name": n, "Current": c, "Previous": p, "Currency": "USD", "Day": day}
        rows = [item("total", "Total", 100.0, 50.0), item("day", "2026-12-29", 100.0, 50.0)]
        rows += [item(s, f"`@everyone` {i} " + "n" * 400, 10.0, 5.0) for s in ("service", "resourceGroup", "user", "up", "down") for i in range(5)]
        d = digest.summarize(rows, [row("n" * 500)] * 30, dt.date(2026, 12, 29))
        self.assertIn("only 1 of 7 days", digest.headline(d[0], notify.money))
        self.assertEqual([digest.tone({"days": 7, "total": {"Current": c, "Previous": 100}}) for c in (120, 80, 102)], ["up", "down", "flat"])
        self.assertEqual(digest.breakdown(d[0], "service")[-1], ("Everything else", 50.0, ""))
        args = (self.rule, d, notify.money, notify.plain, notify.sparkline)
        e = digest.discord(*args)[0]["embeds"][0]
        self.assertLessEqual(max(len(f["value"]) for f in e["fields"]), 1024)
        self.assertLessEqual(len(e["title"] + e["description"] + e["footer"]["text"]) + sum(len(f["name"] + f["value"]) for f in e["fields"]), 6000)
        self.assertTrue(all(f["value"].count("```") in (0, 2) for f in e["fields"]))
        card = digest.teams(*args)[0]
        self.assertLessEqual(len(json.dumps(card).encode()), notify.TEAMS_MAX_BYTES)
        tables = [b for b in card["attachments"][0]["content"]["body"] if b["type"] == "Table"]
        self.assertEqual([[len(r["cells"]) for r in t["rows"]] for t in tables], [[4] * 6, [4] * 6, [4] * 9])   # header + 5, 5 and 8 rows
        self.assertEqual(digest.movers(d[0], "up")[1][1:], ("5.00", "10.00", "+100%"))
        self.assertEqual(len({len(line) for line in digest.text_table(digest.movers(d[0], "up"), digest.MOVER_LAYOUT).splitlines()}), 1)   # aligned
        self.assertEqual(digest.more_alerts(d[0]), "+22 more")
        dbu = {**d[0], "alerts": [{**row("a"), "Currency": "DBU", "Current": 100.0, "Baseline": 0.0}]}
        self.assertEqual(digest.alert_rows(dbu)[1][1:], ("a", "100.00 DBU", "new"))   # never shown as money
        self.assertIn("None", json.dumps(digest.teams(self.rule, [{**d[0], "alerts": []}], *args[2:])[0]))

    def test_pipeline_rules_are_up_to_date(self):
        text = (Path(build.__file__).parent / "rules.json").read_text(encoding="utf-8")
        self.assertEqual(text, build.build(), "run: python pipeline/build.py")

    def test_team_scope_rules(self):
        for bad in ([], ["aaaa"], ["/subscriptions/a') or (1==1"], [""]):
            with self.assertRaises(ValueError):
                notify.scope_filter(bad)
        for bad in ([], ["a') or (1==1"], ["/subscriptions/a"]):
            with self.assertRaises(ValueError):
                notify.scope_filter(bad, "x_ResourceGroupName")
        with self.assertRaises(ValueError):
            notify.scope_filter(["a"], "Tags")
        rules = {r["id"]: r for r in notify.load_rules()}
        with self.assertRaises(ValueError):   # no subscription in that data
            notify.render_query(rules["databricks-run-as-spike"], scope=notify.scope_filter(["/subscriptions/a"]))
        with self.assertRaises(ValueError):   # reads costs around the filter
            notify.render_query({**self.rule, "query": "Costs() | count"})
        # switched on, the Databricks rule must not reach a team's digest
        on = [{**r, "enabled": True} for r in rules.values()]
        with mock.patch.object(notify, "load_rules", lambda: on):
            built = {r["id"]: r for r in json.loads(build.build())}
        self.assertTrue(built["databricks-run-as-spike"]["allSubscriptionsOnly"])
        self.assertIn("DatabricksSystemTableFull", built["weekly-digest"]["query"])
        self.assertNotIn("DatabricksSystemTableFull", built["weekly-digest"]["teamQuery"])

    @unittest.skipUnless((Path(build.__file__).resolve().parents[2] / "scripts" / "gen_rls.py").exists(), "outside the repo")
    def test_channels_from_the_rls_config(self):
        example = str(Path(build.__file__).resolve().parents[2] / "scripts" / "teams.example.yaml")
        found = build.channels(example, [])["parameters"]["channels"]["value"]
        self.assertEqual([(c["id"], c["allSubscriptions"], len(c["scopes"])) for c in found],
                         [("all", True, 0), ("team-a", False, 2), ("team-b", False, 1)])
        self.assertEqual([c["id"] for c in build.channels(example, ["team-b"])["parameters"]["channels"]["value"]], ["all", "team-b"])
        with self.assertRaises(SystemExit):
            build.channels(example, ["nope"])

    def test_parameters_must_be_numbers(self):
        with self.assertRaises(ValueError):
            notify.render_query({**self.rule, "parameters": {"n": "1; .drop"}})

    def test_post(self):
        got = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204 if self.path == "/ok" else 400)
                self.end_headers()

            def log_message(self, *a): pass

        s = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{s.server_port}"
        notify.post(base + "/ok", {"a": 1})
        with self.assertRaises(SystemExit) as e:
            notify.post(base + "/secret", {})
        s.shutdown()
        s.server_close()
        self.assertEqual(got[0], {"a": 1})
        self.assertNotIn("secret", str(e.exception))


if __name__ == "__main__":
    unittest.main()
