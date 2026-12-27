"""ADX unreachable (cluster stopped or starting): the chat says so at once instead of hanging on every query."""
import asyncio
import unittest

from finops_nl.adx import AdxError, AdxUnavailable, is_unreachable
from finops_nl.config import Settings
from finops_nl.tools import UNAVAILABLE_MESSAGE, ToolRunner, session_profile

S = Settings(adx_cluster_uri="https://x.kusto.windows.net", adx_database="Hub", llm_rows=3, max_tool_iterations=3)
REFS = {"query_catalog": "", "schema": "", "weekly_report": ""}


class DownAdx:
    def __init__(self):
        self.calls = 0

    def query(self, kql, **_):
        self.calls += 1
        raise AdxUnavailable("Failed to process network request for the endpoint: https://x/v1/rest/auth/metadata")


class Unavailable(unittest.TestCase):
    def test_classification(self):
        msg = "Failed to process network request for the endpoint: https://x.kusto.windows.net/v1/rest/auth/metadata"
        self.assertTrue(is_unreachable(RuntimeError(msg), msg))

        class ConnectionError(Exception):  # noqa: A001 - same name as requests' exception
            pass
        self.assertTrue(is_unreachable(ConnectionError("x"), "x"))
        self.assertFalse(is_unreachable(RuntimeError("Semantic error: 'Foo' not found"), "Semantic error: 'Foo' not found"))
        self.assertTrue(issubclass(AdxUnavailable, AdxError))  # older callers still catch it

    def test_runner_stops_after_first_unreachable_query(self):
        adx = DownAdx()
        r = ToolRunner(S, adx, REFS)
        first = asyncio.run(r.run("run_kql", {"kql": "Costs_v1_2() | take 1"}))
        second = asyncio.run(r.run("run_kql", {"kql": "Costs_v1_2() | take 2"}))
        self.assertTrue(first.is_error and second.is_error)
        self.assertEqual(first.content, UNAVAILABLE_MESSAGE)
        self.assertTrue(r.unavailable)
        self.assertEqual(adx.calls, 1)  # the second query didn't wait for the cluster again

    def test_profile_raises_only_when_asked(self):
        with self.assertRaises(AdxUnavailable):
            asyncio.run(session_profile(DownAdx(), raise_unavailable=True))
        self.assertEqual(asyncio.run(session_profile(DownAdx())).subscriptions, [])  # A2A keeps the old behavior


if __name__ == "__main__":
    unittest.main()
