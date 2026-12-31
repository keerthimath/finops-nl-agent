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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notify  # noqa: E402

EMULATOR = os.environ.get("KUSTO_EMULATOR", "http://127.0.0.1:8080")
DB = "NetDefaultDB"
DAY = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=2)


RESOURCE_GROUPS = {"sub-spike": "RG-Spike", "sub-flat": "rg-flat", "users": "rg-users"}   # by subscription


def mgmt(csl):
    req = urllib.request.Request(EMULATOR + "/v1/rest/mgmt", data=json.dumps({"db": DB, "csl": csl}).encode(),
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
        mgmt(".create table FakeCosts (ChargePeriodStart:datetime, SubAccountId:string, SubAccountName:string, Tags:dynamic, x_ResourceGroupName:string,"
             " ServiceName:string, ChargeCategory:string, EffectiveCost:real, BillingCurrency:string)")
        lines = [json.dumps({"ChargePeriodStart": (DAY + dt.timedelta(days=o)).isoformat(), "SubAccountId": "/subscriptions/" + s,
                             "SubAccountName": s, "Tags": t, "x_ResourceGroupName": RESOURCE_GROUPS.get(s, ""), "ServiceName": v, "ChargeCategory": "Usage", "EffectiveCost": c,
                             "BillingCurrency": u}) for o, s, t, v, c, u in fake_costs()]
        mgmt(".ingest inline into table FakeCosts with (format=multijson) <|\n" + "\n".join(lines))
        mgmt(".create-or-alter function Costs_v1_2() { FakeCosts }")
        cls.rules = {r["id"]: r for r in notify.load_rules()}

    def run_rule(self, name, **params):
        return notify.run_query(EMULATOR, DB, notify.render_query(self.rules[name], params), None)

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
