"""The weekly digest message (rules/weekly-digest.*): totals, breakdowns, biggest changes and the week's alerts."""
from __future__ import annotations

import datetime as dt

COLUMNS = {"Section", "Name", "Current", "Previous", "Currency", "Day"}
BREAKDOWNS = (("service", "By service"), ("resourceGroup", "By resource group"), ("user", "By user (owner tag)"))
MAX_ALERTS = 8


def change(cur: float, prev: float) -> str:
    if prev < 0.01:
        return "new" if cur >= 0.01 else "no change"
    pct = 100 * (cur - prev) / prev
    return "no change" if abs(pct) < 0.5 else f"{pct:+,.0f}%"


def summarize(rows: list[dict], alerts: list[dict], end: dt.date) -> list[dict]:
    """One digest per currency (amounts in different currencies are never added up); one with days=0 if there is no data."""
    out = []
    dates = [(end - dt.timedelta(days=6 - i)).isoformat() for i in range(7)]
    totals = sorted((r for r in rows if r["Section"] == "total"), key=lambda r: -r["Current"])
    for total in totals or [{"Currency": "", "Current": 0.0, "Previous": 0.0}]:
        mine = [r for r in rows if r["Currency"] == total["Currency"]]
        by_day = {r["Name"]: r["Current"] for r in mine if r["Section"] == "day"}
        out.append({"period": f"{dates[0]} to {dates[-1]}", "currency": total["Currency"], "total": total,
                    "days": sum(1 for d in dates if by_day.get(d)), "daily": [(d, by_day.get(d, 0.0)) for d in dates],
                    **{s: [r for r in mine if r["Section"] == s] for s in ("service", "resourceGroup", "user", "up", "down")},
                    "alerts": [a for a in alerts if not totals or a["Currency"] in (total["Currency"], "DBU")]})
    return out


def tone(d: dict) -> str:
    """up = notably more than last week, down = notably less, flat = within 5%."""
    cur, prev = d["total"]["Current"], d["total"]["Previous"]
    if not d["days"]:
        return "none"
    return "up" if cur > prev * 1.05 else "down" if cur < prev * 0.95 else "flat"


# Color always comes with words or a sign, so nothing depends on seeing it. Red = costs more, green = costs less.
DISCORD_COLOR = {"up": 0xD03B3B, "down": 0x199E70, "flat": 0x3987E5, "none": 0xC98500}
TEAMS_COLOR = {"up": "Attention", "down": "Good", "flat": "Accent", "none": "Warning"}


def headline(d: dict, money) -> str:
    t = d["total"]
    if not d["days"]:
        return "No cost data for this week. Check that cost exports and hub ingestion are running."
    text = f"{money(t['Current'], d['currency'])}, {change(t['Current'], t['Previous'])} from {money(t['Previous'], d['currency'])} the week before"
    return text + (f". Incomplete: only {d['days']} of 7 days have cost data" if d["days"] < 7 else "")


def breakdown(d: dict, section: str) -> list[tuple[str, float, str]]:
    """Top items plus what is left, so the parts add up to the total (users: only cost that has an owner tag)."""
    items = [(r["Name"], r["Current"], change(r["Current"], r["Previous"])) for r in d[section]]
    rest = round(d["total"]["Current"] - sum(v for _, v, _ in items), 2)
    if items and rest >= 0.01:
        items.append(("Other or untagged" if section == "user" else "Everything else", rest, ""))
    return items


def movers(d: dict, section: str) -> list[tuple[str, str, str, str]]:
    """Table rows, header first: resource, week before, this week, change."""
    return [(f"Resource ({d['currency']})", "Week before", "This week", "Change")] + [
        (r["Name"], f"{r['Previous']:,.2f}", f"{r['Current']:,.2f}", change(r["Current"], r["Previous"])) for r in d[section]]


def text_table(rows: list[tuple[str, str, str, str]]) -> str:
    """Aligned columns for a code block (Discord has no tables)."""
    return "\n".join(f"{n.replace('`', chr(39))[:26]:26} {a:>11} {b:>10} {c:>7}" for n, a, b, c in rows)


def alert_lines(d: dict, money, plain) -> list[str]:
    lines = [f"{a['Day'][5:10]} {plain(a['Subject'])}: {money(a['Current'], a['Currency'])}, " + (
                 f"usually {money(a['Baseline'], a['Currency'])}" if a["Baseline"] >= 0.01 else "new")
             for a in d["alerts"][:MAX_ALERTS]]
    if len(d["alerts"]) > MAX_ALERTS:
        lines.append(f"+{len(d['alerts']) - MAX_ALERTS} more")
    return lines or ["None"]


def bars(items: list[tuple[str, float, str]]) -> str:
    """Text bar chart for channels without charts; goes in a code block, so backticks must not end it."""
    top = max((v for _, v, _ in items), default=0) or 1
    return "\n".join(f"{n.replace('`', chr(39))[:22]:22} {'█' * max(1, round(v / top * 10)):10} {v:>10,.2f} {c}".rstrip() for n, v, c in items)


def discord(rule: dict, digests: list[dict], money, plain, sparkline, link: str | None = None) -> list[dict]:
    out = []
    for d in digests:
        fields = []
        if d["days"]:
            values = [v for _, v in d["daily"]]
            fields.append({"name": "Daily cost", "value": f"`{sparkline(values)}` {min(values):,.2f} to {max(values):,.2f} {d['currency']}"})
            fields += [{"name": name, "value": f"```\n{bars(breakdown(d, s))[:1000]}\n```"} for s, name in BREAKDOWNS if d[s]]
            fields += [{"name": name, "value": f"```\n{text_table(movers(d, s))[:1000]}\n```"}
                       for s, name in (("up", "🔴 Biggest increases"), ("down", "🟢 Biggest decreases")) if d[s]]
            fields.append({"name": "🟠 Alerts this week", "value": "\n".join(alert_lines(d, money, plain))[:1024]})
        out.append({"content": f"**{rule['title']}**", "allowed_mentions": {"parse": []}, "embeds": [{
            "title": d["period"], "description": f"**{headline(d, money)}**", "color": DISCORD_COLOR[tone(d)], "fields": fields,
            "footer": {"text": f"{rule['id']} | UTC days, amortized cost"}, **({"url": link} if link else {})}]})
    return out


def teams(rule: dict, digests: list[dict], money, plain, sparkline, link: str | None = None) -> list[dict]:
    def text(t, **kw):
        return {"type": "TextBlock", "wrap": True, "text": t, **kw}

    def chart(kind, title, data, fallback, color):
        return {"type": kind, "title": title, "color": color, "data": [{"x": x, "y": y} for x, y in data],
                "fallback": text(fallback, fontType="Monospace")}

    def table(rows, color):
        def cell(value, i, j):
            style = {"weight": "Bolder"} if i == 0 else {"color": color, "weight": "Bolder"} if j == 3 else {}
            return {"type": "TableCell", "items": [text(plain(value)[:90], **style)]}
        return {"type": "Table", "firstRowAsHeader": True, "gridStyle": "default",
                "columns": [{"width": 4}] + [{"width": w, "horizontalCellContentAlignment": "Right"} for w in (2, 2, 2)],
                "rows": [{"type": "TableRow", "cells": [cell(v, i, j) for j, v in enumerate(r)]} for i, r in enumerate(rows)]}

    out = []
    for d in digests:
        body = [{"type": "Container", "style": "accent", "bleed": True, "items": [
                    text(rule["title"], size="Large", weight="Bolder"), text(d["period"], spacing="None")]},
                text(headline(d, money), weight="Bolder", size="Medium", color=TEAMS_COLOR[tone(d)])]
        if d["days"]:
            body.append(chart("Chart.VerticalBar", f"Daily cost ({d['currency']})", [(x[5:], y) for x, y in d["daily"]],
                              sparkline([v for _, v in d["daily"]]), "categoricalBlue"))
            for (s, name), color in zip(BREAKDOWNS, ("categoricalTeal", "categoricalPurple", "categoricalMarigold")):
                if d[s]:
                    items = breakdown(d, s)
                    body += [text(name, weight="Bolder", separator=True),
                             chart("Chart.HorizontalBar", f"{name} ({d['currency']})", [(f"{n[:40]} ({c})" if c else n[:40], v) for n, v, c in items],
                                   "\n\n".join(f"{plain(n)[:60]}: {v:,.2f} {c}".rstrip() for n, v, c in items), color)]
            for s, name in (("up", "Biggest increases"), ("down", "Biggest decreases")):
                if d[s]:
                    body += [text(name, weight="Bolder", separator=True, color=TEAMS_COLOR[s]), table(movers(d, s), TEAMS_COLOR[s])]
            body += [text("Alerts this week", weight="Bolder", separator=True, color="Warning"), text("\n\n".join(alert_lines(d, money, plain)))]
        card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
                "msteams": {"width": "Full"}, "body": body}
        if link:
            card["actions"] = [{"type": "Action.OpenUrl", "title": "Open dashboard", "url": link}]
        out.append({"type": "message", "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]})
    return out


TEMPLATES = {"discord": discord, "teams": teams}
