"""Builds the weekly report from made-up numbers on the local Kusto engine: python samples/report_sample.py <output folder>"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import notify  # noqa: E402

R = [("total", "Total", 4312.48, 3654.90)]
R += [("day", d, c, p) for d, c, p in zip(("2026-10-09", "2026-10-10", "2026-10-11", "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15"),
      (548.10, 401.22, 389.75, 562.40, 590.18, 611.03, 1209.80), (531.44, 398.10, 392.61, 577.02, 584.90, 580.33, 590.50))]
R += [("service", *x) for x in (("Azure Databricks", 1621.35, 1102.40), ("Virtual Machines", 988.20, 1004.75), ("Azure OpenAI", 612.90, 214.10), ("Azure SQL Database", 402.16, 401.98),
      ("Storage", 288.44, 301.20), ("Azure Kubernetes Service", 201.75, 214.33), ("Azure Monitor", 96.12, 88.40), ("Azure Data Factory", 41.80, 262.55), ("Key Vault", 3.12, 3.10))]
R += [("resourceGroup", *x) for x in (("rg-analytics-prod", 1874.02, 1398.60), ("rg-web-prod", 1120.55, 1131.20), ("rg-ai-sandbox", 640.11, 231.90), ("rg-data-shared", 455.30, 652.75), ("rg-web-dev", 180.40, 201.25))]
R += [("user", *x) for x in (("dana@example.com", 1204.66, 702.31), ("sam@example.com", 840.12, 851.70), ("priya@example.com", 611.48, 209.95), ("svc-etl@example.com", 388.02, 590.44))]
R += [("up", *x) for x in (("dbw-analytics (rg-analytics-prod)", 1621.35, 1102.40), ("oai-experiments (rg-ai-sandbox)", 612.90, 214.10), ("vm-batch-07 (rg-analytics-prod)", 148.20, 0.0), ("log-shared (rg-data-shared)", 96.12, 88.40))]
R += [("down", *x) for x in (("adf-nightly (rg-data-shared)", 41.80, 262.55), ("vm-old-build (rg-web-dev)", 0.0, 96.30), ("aks-web (rg-web-prod)", 201.75, 214.33))]
A = [("2026-10-15", 1, "dana@example.com", 512.40, 101.20), ("2026-10-15", 1, "priya@example.com", 402.75, 30.10), ("2026-10-15", 0, "Contoso Production", 1209.80, 584.00), ("2026-10-12", 1, "Resource group rg-<test> & co", 61.00, 0.0)]


def query(rows=R, alerts=A, title="Weekly cost digest: Team A (made-up data)", last="2026-10-15"):
    s = json.dumps
    lib = lambda n: (ROOT / "rules" / "lib" / n).read_text(encoding="utf-8")
    items = ", ".join(f"{s(a)}, {s(b)}, {float(c)}, {float(d)}, 'USD', datetime({last})" for a, b, c, d in rows)
    al = ", ".join(f"datetime({d}), {n}, {s(who)}, {float(c)}, {float(b)}, 'USD'" for d, n, who, c, b in alerts)
    return (f"let ruleTitle = {s(title)};\nlet link = '';\n" + lib("teams.kql") + f"let lag = toint((startofday(now()) - datetime({last})) / 1d);\n"
            + f"let reportItems = datatable(Section:string, Name:string, Current:real, Previous:real, Currency:string, Day:datetime) [{items}];\n"
            + f"let weekAlerts = datatable(Day:datetime, RuleNo:long, Subject:string, Current:real, Baseline:real, Currency:string) [{al}];\n" + lib("report.kql") + "reports")


if __name__ == "__main__":
    for r in notify.run_query("http://127.0.0.1:8080", "NetDefaultDB", query(), None, {"Name", "Html"}):
        p = Path(sys.argv[1]) / r["Name"]
        p.write_text(r["Html"], encoding="utf-8")
        print(p, len(r["Html"].encode()))
