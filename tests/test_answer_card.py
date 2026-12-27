"""Answer card: the scope chip matches the filter that ran, totals and month-over-month come from the rows,
follow-ups fit the scope, and the chat prompt variant drops the closing line and confidence."""
import datetime as dt
import unittest

from finops_nl.adx import QueryResult
from finops_nl.agent import UI_ANSWER_REPLACEMENTS, build_system_prompt
from finops_nl.answer_card import (
    MAX_CSV_ROWS,
    build_card,
    kql_period,
    kql_scope,
    next_subscriptions,
    tile_scope,
)
from finops_nl.tools import ToolOutcome

TODAY = dt.date(2026, 12, 18)
SUBS = ["Sandbox-Dev", "Data-Prod", "Web-Prod"]


def kql_outcome(kql, columns, rows, truncated=False):
    return ToolOutcome("run_kql", "", kql=kql, result=QueryResult(columns, rows, len(rows), truncated))


MONTHLY_SUB = kql_outcome(
    'Costs_v1_2()\n| where SubAccountName in~ ("Sandbox-Dev")\n'
    "| where ChargePeriodStart >= startofmonth(now(), -2) and ChargePeriodStart < startofmonth(now())\n"
    "| summarize EffectiveCost = sum(EffectiveCost) by BillingPeriodStart",
    ["BillingPeriodStart", "EffectiveCost"],
    [["2026-10-01T00:00:00Z", 5193.88], ["2026-11-01T00:00:00Z", 3507.52]])

ALL_BY_SUB = kql_outcome(
    "Costs_v1_2()\n| where ChargePeriodStart >= startofmonth(now(), -1) and ChargePeriodStart < startofmonth(now())\n"
    "| summarize Cost = sum(EffectiveCost) by SubAccountName | order by Cost desc",
    ["SubAccountName", "Cost"], [["Sandbox-Dev", 12480.2], ["Data-Prod", 8905.75], ["Web-Prod", 6320.4]])


def card(outcomes, question="q", previous=None):
    return build_card(outcomes, question, currency="USD", subscriptions=SUBS, previous_subscriptions=previous,
                      today=TODAY)


class ScopeChip(unittest.TestCase):
    def test_chip_is_the_filter_that_ran(self):
        c = card([MONTHLY_SUB], "Overall cost of Sandbox-Dev over the last two months")
        self.assertEqual(c.chips[0]["label"], "Subscription: Sandbox-Dev")
        self.assertTrue(c.chips[0]["filtered"])
        self.assertNotIn("All your subscriptions", " ".join(ch["label"] for ch in c.chips))
        self.assertIsNone(c.warning)

    def test_unfiltered_query_says_all(self):
        c = card([ALL_BY_SUB], "What did we spend last month, by subscription?")
        self.assertEqual(c.chips[0]["label"], "All your subscriptions (3)")
        self.assertFalse(c.chips[0]["filtered"])

    def test_named_subscription_but_no_filter_warns(self):
        c = card([ALL_BY_SUB], "What did Sandbox Dev cost last month?")
        self.assertEqual(c.chips[0]["label"], "All your subscriptions (3)")  # the truth, not the question
        self.assertIn("Sandbox-Dev", c.warning["text"])
        self.assertIn("Sandbox-Dev", c.warning["action"]["message"])

    def test_scope_carried_from_earlier_turn_warns_unless_widened(self):
        self.assertIsNotNone(card([ALL_BY_SUB], "And the top services last month?", previous=["Sandbox-Dev"]).warning)
        self.assertIsNone(card([ALL_BY_SUB], "Now across all subscriptions", previous=["Sandbox-Dev"]).warning)

    def test_filtered_to_another_subscription_warns(self):
        c = card([MONTHLY_SUB], "What did Data-Prod cost?")
        self.assertIn("filtered to Sandbox-Dev", c.warning["text"])

    def test_kql_scope_reads_where_clauses_only(self):
        s = kql_scope('Costs_v1_2() | where x_ResourceGroupName =~ "rg-a" | extend F = SubAccountName == "X" '
                      "| summarize sum(EffectiveCost) by SubAccountName")
        self.assertEqual(s.level, "resource_group")
        self.assertEqual(s.values(("SubAccountName",)), [])

    def test_kql_scope_ops(self):
        s = kql_scope('T | where SubAccountName in~ ("A", "B") and ServiceName != "Bandwidth"\n| where ResourceName has "vm"')
        self.assertEqual(s.values(("SubAccountName",)), ["A", "B"])
        self.assertEqual(s.level, "resource")
        ops = {(f.column, f.op) for f in s.filters}
        self.assertIn(("ServiceName", "not"), ops)
        self.assertIn(("ResourceName", "match"), ops)
        self.assertEqual(kql_scope("T | where SubAccountName in (subs)").filters[0].op, "match")

    def test_tile_scope_from_args_not_tile_body(self):
        tile = ToolOutcome("run_dashboard_query", "", tile="t1",
                           kql='let x=1; T | where SubAccountName == "Total" | extend y = SubAccountName == "A"',
                           result=ALL_BY_SUB.result, scope=[{"column": "SubAccountName", "values": ["Web-Prod"]}])
        c = card([tile])
        self.assertEqual(c.chips[0]["label"], "Subscription: Web-Prod")
        self.assertEqual(tile_scope(None, {"subscriptionNames": ["A"]}).values(("SubAccountName",)), ["A"])
        self.assertEqual(tile_scope(None, {"subscriptionNames": []}).level, "all")

    def test_next_subscriptions(self):
        self.assertEqual(next_subscriptions(card([MONTHLY_SUB]), None), ["Sandbox-Dev"])
        self.assertIsNone(next_subscriptions(card([ALL_BY_SUB], "across all"), ["Sandbox-Dev"]))
        self.assertEqual(next_subscriptions(None, ["Sandbox-Dev"]), ["Sandbox-Dev"])


class Headline(unittest.TestCase):
    def test_total_and_month_over_month(self):
        h = card([MONTHLY_SUB]).headline
        self.assertEqual(h["total"], "$8,701.40")
        self.assertEqual(h["change"]["direction"], "down")
        self.assertEqual(h["change"]["text"], "November down $1,686.36 (32.5%) from October")
        self.assertIn("Oct – Nov 2026", h["label"])

    def test_current_month_not_compared(self):
        o = kql_outcome("T", ["BillingPeriodStart", "EffectiveCost"],
                        [["2026-11-01T00:00:00Z", 100.0], ["2026-12-01T00:00:00Z", 40.0]])
        h = card([o]).headline
        self.assertIsNone(h["change"])
        self.assertIn("December 2026 is still in progress", h["note"])

    def test_one_month_note(self):
        h = card([ALL_BY_SUB]).headline
        self.assertEqual(h["total"], "$27,706.35")
        self.assertIn("one month only", h["note"])
        self.assertIn("Nov 2026", h["label"])

    def test_no_total_when_truncated_or_mixed_currency(self):
        o = kql_outcome("T", ["SubAccountName", "Cost"], [["A", 1.0], ["B", 2.0]], truncated=True)
        self.assertIsNone(card([o]).headline["total"])
        o = kql_outcome("T", ["SubAccountName", "BillingCurrency", "Cost"], [["A", "USD", 1.0], ["B", "EUR", 2.0]])
        self.assertIsNone(card([o]).headline["total"])

    def test_total_row_not_double_counted(self):
        o = kql_outcome("T", ["SubAccountName", "Cost"], [["A", 1.0], ["B", 2.0], ["Total", 3.0]])
        self.assertEqual(card([o]).headline["total"], "$3.00")

    def test_period_from_let_variables(self):
        kql = ("let start = datetime(2026-10-01);\nlet end = datetime(2026-10-16);\nCosts_v1_2()\n"
               "| where ChargePeriodStart >= start and ChargePeriodStart < end\n| summarize Cost = sum(EffectiveCost) by ServiceName")
        self.assertEqual(kql_period(kql, TODAY), (dt.date(2026, 10, 1), dt.date(2026, 10, 16)))
        c = card([kql_outcome(kql, ["ServiceName", "Cost"], [["VM", 2.0], ["SQL", 1.0]])])
        self.assertIn("Oct 1 – Oct 15, 2026", [ch["label"] for ch in c.chips])

    def test_period_from_kql(self):
        self.assertEqual(kql_period("where ChargePeriodStart >= ago(30d)", TODAY)[0], dt.date(2026, 11, 18))
        lo, hi = kql_period("where ChargePeriodStart >= startofmonth(now(), -1) and ChargePeriodStart < "
                            "startofmonth(now())", TODAY)
        self.assertEqual((lo, hi), (dt.date(2026, 11, 1), dt.date(2026, 12, 1)))


class Views(unittest.TestCase):
    def test_one_chart_and_table_and_csv(self):
        c = card([MONTHLY_SUB])
        self.assertEqual(c.chart["kind"], "column")
        self.assertEqual(c.chart["x"], ["Oct 2026", "Nov 2026"])
        self.assertEqual(c.table["rows"][0], ["2026-10-01", "$5,193.88"])
        self.assertEqual(c.csv["rows"][0], ["2026-10-01T00:00:00Z", 5193.88])
        self.assertTrue(c.csv["filename"].endswith(".csv"))

    def test_plotly_figure_with_svg_fallback(self):
        c = build_card([MONTHLY_SUB], "q", currency="USD", subscriptions=SUBS, today=TODAY,
                       figure_builder=lambda spec: {"data": [{"type": "bar", "n": len(spec.series)}], "layout": {}})
        self.assertEqual(c.figure["data"][0]["type"], "bar")
        self.assertIn("figure", c.as_props())
        self.assertIsNotNone(c.chart)  # the SVG fallback is always there

        def boom(spec):
            raise RuntimeError("plotly missing")
        c = build_card([MONTHLY_SUB], "q", currency="USD", subscriptions=SUBS, today=TODAY, figure_builder=boom)
        self.assertIsNone(c.figure)
        self.assertIsNotNone(c.chart)

    def test_real_plotly_figure_is_json(self):
        try:
            import plotly  # noqa: F401
        except ImportError:
            self.skipTest("plotly not installed")
        import json

        from finops_nl.charts import to_figure
        c = build_card([MONTHLY_SUB], "q", currency="USD", subscriptions=SUBS, today=TODAY,
                       figure_builder=lambda spec: json.loads(to_figure(spec, "USD").to_json()))
        self.assertTrue(c.figure["data"])
        json.dumps(c.figure)  # serializable as element props

    def test_ranked_bars_fold_others(self):
        rows = [[f"S{i:02d}", float(100 - i)] for i in range(20)]
        o = kql_outcome("T", ["SubAccountName", "Cost"], rows)
        bars = card([o]).chart["bars"]
        self.assertEqual(len(bars), 13)
        self.assertEqual(bars[-1]["label"], "8 others")

    def test_csv_capped(self):
        rows = [[f"R{i}", 1.0] for i in range(MAX_CSV_ROWS + 10)]
        c = card([kql_outcome("T", ["ResourceName", "Cost"], rows)])
        self.assertEqual(len(c.csv["rows"]), MAX_CSV_ROWS)
        self.assertTrue(c.csv["capped"])

    def test_card_uses_last_successful_query(self):
        failed = ToolOutcome("run_kql", "err", is_error=True, kql="bad")
        self.assertEqual(card([ALL_BY_SUB, MONTHLY_SUB, failed]).chips[0]["label"], "Subscription: Sandbox-Dev")
        self.assertIsNone(card([failed]))
        self.assertIsNone(card([kql_outcome("T", ["SubAccountName", "Cost"], [])]))


class FollowUps(unittest.TestCase):
    def labels(self, c):
        return [f["label"] for f in c.follow_ups]

    def test_subscription_scope(self):
        f = self.labels(card([MONTHLY_SUB]))
        self.assertEqual(f, ["Break down by service", "Break down by resource group", "Why did November drop?",
                             "How is December tracking?"])
        self.assertFalse(any("by subscription" in x for x in f))
        msg = card([MONTHLY_SUB]).follow_ups[0]["message"]
        self.assertIn("Sandbox-Dev", msg)

    def test_all_scope_grouped_by_subscription(self):
        f = self.labels(card([ALL_BY_SUB]))
        self.assertIn("Sandbox-Dev by service", f)
        self.assertNotIn("Break down by subscription", f)

    def test_resource_group_scope(self):
        o = kql_outcome('T | where x_ResourceGroupName in~ ("rg-a")', ["ServiceName", "Cost"], [["VM", 2.0], ["SQL", 1.0]])
        f = self.labels(card([o]))
        self.assertIn("Break down by resource", f)
        self.assertNotIn("Break down by service", f)  # already grouped by service
        self.assertLessEqual(len(f), 4)


class Prompt(unittest.TestCase):
    def test_ui_prompt_drops_closing_line_and_confidence(self):
        ui = build_system_prompt(today=TODAY, ui=True)[0]["text"]
        a2a = build_system_prompt(today=TODAY)[0]["text"]
        self.assertNotIn("closing line", ui)
        self.assertNotIn("State your confidence", ui)
        self.assertIn("No closing metadata line", ui)
        self.assertIn("**Summary:**", ui)
        self.assertIn("**Key insights**", ui)
        self.assertNotIn("**Key insights**", a2a)        # A2A keeps its own format
        self.assertIn("State your confidence", a2a)       # A2A unchanged
        self.assertIn("One closing line", a2a)

    def test_replacement_anchors_exist(self):
        from importlib import resources
        text = resources.files("finops_nl").joinpath("prompts", "system.md").read_text(encoding="utf-8")
        for old in UI_ANSWER_REPLACEMENTS:
            self.assertIn(old, text)


if __name__ == "__main__":
    unittest.main()
