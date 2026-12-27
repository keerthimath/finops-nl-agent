"""The answer card under a chat answer (public/elements/AnswerCard.jsx draws it).

Scope, period, total, month-over-month change, chart and table data, CSV rows and follow-up questions, all
derived from the query result the app already has: no LLM tokens and no extra queries. Everything shown comes from
rows ADX returned for the signed-in user (OBO + RLS); the card adds no data path.

The scope chip is read from the filter the query actually ran with (a dashboard tile's `scope`/subscription
parameter, or the `where` clauses of the model's KQL), never from the conversation or the model's text, so it
can't claim a filter that didn't run. When the user named a subscription (now or earlier) and the query wasn't
filtered to it, the card says so and offers to ask again.

Pure Python: tested in tests/test_answer_card.py.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .adx import QueryResult
from .charts import (
    MAX_SERIES,
    OTHER_COLOR,
    PREFERRED_VALUE,
    SERIES_COLORS,
    _as_time,
    _is_number,
    chart_spec,
    infer_visual,
)

QUERY_TOOLS = ("run_kql", "run_dashboard_query")
MAX_TABLE_ROWS = 100      # rows the table view shows
MAX_CSV_ROWS = 500        # rows the CSV holds (the result's own cap applies first)
MAX_BARS = 12             # ranked bars before the rest fold into "N others"
MAX_FOLLOW_UPS = 4

SUBSCRIPTION_COLS = ("SubAccountName", "SubAccountId")
RG_COLS = ("x_ResourceGroupName",)
RESOURCE_COLS = ("ResourceName", "ResourceId")
SERVICE_COLS = ("ServiceName", "ServiceCategory", "x_SkuMeterCategory")
FILTER_COLS = SUBSCRIPTION_COLS + RG_COLS + RESOURCE_COLS + SERVICE_COLS + ("ResourceType", "RegionName",
                                                                            "BillingAccountName")
LABELS = {"SubAccountName": "Subscription", "SubAccountId": "Subscription ID", "x_ResourceGroupName": "Resource group",
          "ResourceName": "Resource", "ResourceId": "Resource", "ResourceType": "Resource type",
          "ServiceName": "Service", "ServiceCategory": "Service category", "x_SkuMeterCategory": "Meter category",
          "RegionName": "Region", "BillingAccountName": "Billing account"}
METRICS = {"EffectiveCost": "Effective cost", "BilledCost": "Billed cost", "ListCost": "List cost",
           "ContractedCost": "Contracted cost"}
SYMBOLS = {"USD": "$", "CAD": "CA$", "AUD": "A$", "EUR": "€", "GBP": "£", "JPY": "¥", "INR": "₹"}
GROUP_DIMS = {"subscription": ("SubAccountName", "SubAccountId"), "resource_group": RG_COLS,
              "resource": RESOURCE_COLS, "service": SERVICE_COLS}
WIDENING = re.compile(r"\b(all|every|across|overall|total|other|others|each)\b", re.IGNORECASE)


# ---------------------------------------------------------------- scope: the filters that ran

@dataclass
class Filter:
    column: str
    op: str                       # "in" (exact values), "not" (excluded values), "match" (has / contains ...)
    values: list[str] = field(default_factory=list)


@dataclass
class Scope:
    filters: list[Filter] = field(default_factory=list)

    def values(self, columns: tuple[str, ...]) -> list[str]:
        return [v for f in self.filters if f.column in columns and f.op == "in" for v in f.values]

    def has(self, columns: tuple[str, ...]) -> bool:
        return any(f.column in columns and f.op in ("in", "match") for f in self.filters)

    @property
    def level(self) -> str:
        """The narrowest org level the query was filtered to: resource > resource_group > subscription > all."""
        for level, cols in (("resource", RESOURCE_COLS), ("resource_group", RG_COLS),
                            ("subscription", SUBSCRIPTION_COLS)):
            if self.has(cols):
                return level
        return "all"


_STR = r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\''
_STR_RE = re.compile(_STR)
_FILTER_RE = re.compile(
    r"(?<![\w.'\"])(?P<col>" + "|".join(FILTER_COLS) + r")\s*"
    r"(?P<op>!in~|!in|in~|in|==|=~|!=|!~|has_any|has_cs|has|contains_cs|contains|startswith|endswith|hasprefix)\s*"
    r"(?P<val>\((?:[^()\"']|" + _STR + r")*\)|" + _STR + ")")
_WHERE_RE = re.compile(r"\bwhere\b(.*?)(?=\n\s*\||\|\s*[a-z-]+\b|;|$)", re.DOTALL | re.IGNORECASE)


def _unquote(s: str) -> str:
    body = s[1:-1]
    return body.replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")


def kql_scope(kql: str) -> Scope:
    """Filters on org/service columns in the query's `where` clauses (assignments elsewhere are not filters)."""
    filters: list[Filter] = []
    for clause in _WHERE_RE.findall(kql or ""):
        for m in _FILTER_RE.finditer(clause):
            col, op, raw = m.group("col"), m.group("op"), m.group("val")
            values = [_unquote(s) for s in _STR_RE.findall(raw)]
            kind = "not" if op.startswith("!") else "in" if op in ("in", "in~", "==", "=~") else "match"
            if kind == "in" and not values:
                kind = "match"  # e.g. `in (subs)` from a let: filtered, values not readable here
            filters.append(Filter(col, kind, values))
    return _merge(filters)


def tile_scope(scope_arg: Any, params: dict | None) -> Scope:
    """A tile's `scope` argument plus subscription parameters (e.g. subscriptionNames), as the tile runs them."""
    filters = []
    for item in scope_arg or []:
        if isinstance(item, dict) and item.get("column") in FILTER_COLS and item.get("values"):
            filters.append(Filter(item["column"], "in", [str(v) for v in item["values"]]))
    for name, value in (params or {}).items():
        if "subscription" in name.lower() and isinstance(value, list) and value:
            filters.append(Filter("SubAccountName", "in", [str(v) for v in value]))
    return _merge(filters)


def _merge(filters: list[Filter]) -> Scope:
    out: dict[tuple[str, str], Filter] = {}
    for f in filters:
        key = (f.column, f.op)
        if key in out:
            out[key].values += [v for v in f.values if v not in out[key].values]
        else:
            out[key] = Filter(f.column, f.op, list(f.values))
    return Scope(list(out.values()))


def scope_chips(scope: Scope, n_subscriptions: int) -> list[dict]:
    """[{label, title}], first the org scope (always one chip), then other filters."""
    chips = []
    org = [f for f in scope.filters if f.column in SUBSCRIPTION_COLS + RG_COLS + RESOURCE_COLS]
    rest = [f for f in scope.filters if f not in org]
    if not any(f.op in ("in", "match") for f in org):
        n = f" ({n_subscriptions})" if n_subscriptions else ""
        chips.append({"label": f"All your subscriptions{n}", "title": "The query ran with no subscription filter",
                      "filtered": False})
    for f in org + rest:
        chips.append({"label": _filter_label(f), "title": "The filter the query ran with", "filtered": True})
    return chips


def _filter_label(f: Filter) -> str:
    name = LABELS.get(f.column, f.column)
    shown = ", ".join(f.values[:2]) + (f" +{len(f.values) - 2}" if len(f.values) > 2 else "")
    if f.op == "not":
        return f"{name}: not {shown}" if shown else f"{name}: some excluded"
    if f.op == "match":
        return f"{name}: matching “{shown}”" if shown else f"{name}: filtered (see query)"
    plural = {"Subscription": "Subscriptions", "Resource group": "Resource groups", "Resource": "Resources",
              "Service": "Services"}.get(name, name) if len(f.values) > 1 else name
    return f"{plural}: {shown}"


# ---------------------------------------------------------------- period

def _month_start(d: dt.date, shift: int = 0) -> dt.date:
    m = d.month - 1 + shift
    return dt.date(d.year + m // 12, m % 12 + 1, 1)


def _eval_bound(expr: str, today: dt.date) -> dt.date | None:
    e = expr.replace(" ", "")
    if m := re.fullmatch(r"(?:startofday\()?ago\((\d+)d\)\)?", e):
        return today - dt.timedelta(days=int(m.group(1)))
    if m := re.fullmatch(r"startofmonth\(now\(\)(?:,(-?\d+))?\)", e):
        return _month_start(today, int(m.group(1) or 0))
    if m := re.fullmatch(r"startofyear\(now\(\)(?:,(-?\d+))?\)", e):
        return dt.date(today.year + int(m.group(1) or 0), 1, 1)
    if m := re.fullmatch(r"datetime\((\d{4}-\d{2}-\d{2})[^)]*\)", e):
        return dt.date.fromisoformat(m.group(1))
    if e in ("now()", "startofday(now())"):
        return today
    return None


_BOUND_RE = re.compile(r"\b(?:ChargePeriodStart|BillingPeriodStart)\s*(>=|>|<=|<)\s*"
                       r"((?:startofday|startofmonth|startofyear|ago|datetime|now)\((?:[^()]|\([^()]*\))*\)|\w+)")
_LET_RE = re.compile(r"\blet\s+(\w+)\s*=\s*([^;]+);")


def _fmt_range(lo: dt.date, hi_excl: dt.date | None, today: dt.date) -> str:
    """Whole months as 'Oct – Nov 2026' / 'Nov 2026'; otherwise days; an open end reads 'to date'."""
    if hi_excl is None:
        if lo.day == 1 and lo == _month_start(today):
            return f"{lo:%b %Y} to date"
        return f"{_day(lo)} – today"
    last = hi_excl - dt.timedelta(days=1)
    if lo.day == 1 and hi_excl.day == 1:
        if (lo.year, lo.month) == (last.year, last.month):
            return f"{lo:%b %Y}"
        return f"{lo:%b} – {last:%b %Y}" if lo.year == last.year else f"{lo:%b %Y} – {last:%b %Y}"
    return f"{_day(lo)} – {_day(last)}, {last.year}" if lo.year == last.year else f"{_day(lo)}, {lo.year} – {_day(last)}, {last.year}"


def _day(d: dt.date) -> str:
    return f"{d:%b} {d.day}"


def kql_period(kql: str, today: dt.date) -> tuple[dt.date, dt.date | None] | None:
    lo = hi = None
    lets = {name: expr.strip() for name, expr in _LET_RE.findall(kql or "")}  # let start = datetime(...);
    for op, expr in _BOUND_RE.findall(kql or ""):
        d = _eval_bound(lets.get(expr, expr), today)
        if d is None:
            continue
        if op.startswith(">"):
            lo = d if lo is None else max(lo, d)
        else:
            d = d + dt.timedelta(days=1) if op == "<=" else d
            hi = d if hi is None else min(hi, d)
    return (lo, hi) if lo else None


# ---------------------------------------------------------------- result shape

def _cost_col(result: QueryResult) -> int | None:
    cols, rows = result.columns, result.rows
    numeric = [i for i in range(len(cols)) if rows and all(_is_number(r[i]) or r[i] is None for r in rows)
               and any(_is_number(r[i]) for r in rows)]
    for name in PREFERRED_VALUE + tuple(METRICS):
        for i in numeric:
            if cols[i] == name:
                return i
    return next((i for i in numeric if "cost" in cols[i].lower()), None)


def _time_col(result: QueryResult) -> int | None:
    cols, rows = result.columns, result.rows
    for i in range(len(cols)):
        if rows and all(isinstance(r[i], str) and _as_time(r[i]) for r in rows):
            return i
    return None


def _is_total_row(row: list) -> bool:
    return any(isinstance(v, str) and v.strip().lower() in ("total", "grand total") for v in row)


def _metric_label(result: QueryResult, cost_i: int | None, kql: str) -> str:
    if cost_i is not None and result.columns[cost_i] in METRICS:
        return METRICS[result.columns[cost_i]]
    for col, label in METRICS.items():
        if re.search(rf"\b{col}\b", kql or "") and col != "EffectiveCost":
            if not re.search(r"\bEffectiveCost\b", kql or ""):
                return label
    return METRICS["EffectiveCost"]


def money(v: float, currency: str) -> str:
    sym = SYMBOLS.get(currency or "", "")
    sign = "-" if v < 0 else ""
    return f"{sign}{sym}{abs(v):,.2f}" if sym else f"{sign}{abs(v):,.2f} {currency or ''}".rstrip()


# ---------------------------------------------------------------- the card

@dataclass
class Card:
    chips: list[dict]
    headline: dict | None            # {label, total, change: {text, direction} | None, note}
    chart: dict | None               # {kind, x, series: [{name, color, values}], currency}: SVG fallback
    figure: dict | None              # Plotly figure JSON (charts.to_figure): the card draws it with plotly.js
    table: dict                      # {columns, numeric, rows, shown, total_rows}
    csv: dict                        # {filename, columns, rows}
    source: str
    kql: str
    follow_ups: list[dict]           # [{label, message}]
    warning: dict | None             # {text, action: {label, message}}
    scope_subscriptions: list[str]   # exact subscription names the query was filtered to (for the next turn)

    def as_props(self) -> dict:
        return {k: getattr(self, k) for k in ("chips", "headline", "chart", "figure", "table", "csv", "source",
                                              "kql", "follow_ups", "warning")}


def primary_outcome(outcomes: list) -> Any | None:
    """The last query that succeeded with rows and a cost column: the one the card (and the answer) is about."""
    for o in reversed(outcomes):
        if o.name in QUERY_TOOLS and not o.is_error and not o.repeat and o.result and o.result.rows:
            if _cost_col(o.result) is not None or infer_visual(o.result):
                return o
    return None


def outcome_scope(o) -> Scope:
    if o.name == "run_dashboard_query":
        return tile_scope(getattr(o, "scope", None), getattr(o, "params", None))
    return kql_scope(o.kql or "")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def mentioned_subscriptions(question: str, subscriptions: list[str]) -> list[str]:
    q = _norm(question)
    return [s for s in subscriptions if len(_norm(s)) >= 4 and _norm(s) in q]


def build_card(outcomes: list, question: str, *, currency: str, subscriptions: list[str],
               previous_subscriptions: list[str] | None = None, today: dt.date | None = None,
               tile_visual: Callable[[str], str | None] | None = None,
               tile_title: Callable[[str], str | None] | None = None,
               figure_builder: Callable[[Any], dict] | None = None) -> Card | None:
    o = primary_outcome(outcomes)
    if o is None:
        return None
    today = today or dt.date.today()
    result: QueryResult = o.result
    scope = outcome_scope(o)
    cost_i = _cost_col(result)
    time_i = _time_col(result)
    kql = o.kql or ""

    chips = scope_chips(scope, len(subscriptions))
    period_chip, headline, months = _period_and_headline(result, cost_i, time_i, kql, currency, today)
    if period_chip:
        chips.append({"label": period_chip, "title": "Period of the result", "filtered": False})
    chips.append({"label": f"{_metric_label(result, cost_i, kql)} · {currency or 'currency unknown'}",
                  "title": "Cost type and currency", "filtered": False})

    visual = (tile_visual(o.tile) if tile_visual and o.tile else None) or infer_visual(result)
    chart, spec = _chart(result, visual, currency, months is not None)
    figure = None
    if spec is not None and figure_builder is not None:
        try:
            figure = figure_builder(spec)
        except Exception:  # noqa: BLE001 - the SVG fallback still draws the chart
            figure = None

    grouped = {dim for dim, cols in GROUP_DIMS.items() if any(c in result.columns for c in cols)}
    top = _top_value(result, cost_i, grouped)
    change = headline.get("change") if headline else None
    follow_ups = _follow_ups(scope, grouped, top, period_chip, change, months, today)
    warning = _scope_warning(scope, question, subscriptions, previous_subscriptions)

    if o.name == "run_dashboard_query" and o.tile:
        source = (tile_title(o.tile) if tile_title else None) or "Dashboard tile"
        source = f"Dashboard tile: {source}"
    else:
        source = "Query written by the assistant"
    return Card(chips=chips, headline=headline, chart=chart, figure=figure, table=_table(result, currency),
                csv=_csv(result, period_chip), source=source, kql=kql, follow_ups=follow_ups, warning=warning,
                scope_subscriptions=scope.values(("SubAccountName",)))


def _period_and_headline(result, cost_i, time_i, kql, currency, today):
    """(period chip, headline, monthly totals or None). Totals and changes come only from the rows."""
    months: dict[dt.date, float] | None = None
    period = None
    if time_i is not None:
        times = [_as_time(r[time_i]) for r in result.rows]
        lo, hi = min(times).date(), max(times).date()
        monthly = all(t.day == 1 and t.hour == 0 and t.minute == 0 for t in times)
        if monthly:
            period = _fmt_range(lo, _month_start(hi, 1), today)
            if cost_i is not None:
                months = {}
                for r, t in zip(result.rows, times):
                    if not _is_total_row(r):
                        months[t.date()] = months.get(t.date(), 0.0) + float(r[cost_i] or 0)
        else:
            period = _fmt_range(lo, hi + dt.timedelta(days=1), today)
    else:
        bounds = kql_period(kql, today)
        if bounds:
            period = _fmt_range(bounds[0], bounds[1], today)

    if cost_i is None:
        return period, None, months
    currencies = {r[result.columns.index("BillingCurrency")] for r in result.rows} \
        if "BillingCurrency" in result.columns else set()
    if len(currencies) > 1:
        return period, {"label": "Total not shown", "total": None, "change": None,
                        "note": "The result mixes currencies, so it has no single total."}, months
    if result.truncated:
        return period, {"label": "Total not shown", "total": None, "change": None,
                        "note": "The result hit the row limit, so a total would be incomplete."}, months
    total = sum(float(r[cost_i] or 0) for r in result.rows if not _is_total_row(r))
    current = _month_start(today)
    label = f"Total, {period}" if period else "Total"
    change, note = None, None
    if months is not None:
        complete = sorted(m for m in months if m < current)
        if current in months:
            note = f"{current:%B %Y} is still in progress, so it isn't compared."
        if len(complete) >= 2:
            prev, last = complete[-2], complete[-1]
            change = _change(months[prev], months[last], prev, last, currency)
            if current not in months:
                label += f" ({len(complete)} completed months)"
        elif len(months) == 1:
            note = "No month-over-month: this result has one month only."
    elif period and re.fullmatch(r"[A-Z][a-z]{2} \d{4}", period):
        note = "No month-over-month: this result has one month only."
    return period, {"label": label, "total": money(total, currency), "change": change, "note": note}, months


def _change(prev_v: float, last_v: float, prev: dt.date, last: dt.date, currency: str) -> dict:
    diff = last_v - prev_v
    pct = f" ({abs(diff) / prev_v * 100:.1f}%)" if prev_v else ""
    if abs(diff) < 0.005:
        return {"direction": "flat", "text": f"{last:%B} unchanged from {prev:%B}", "month": f"{last:%B}"}
    word = "down" if diff < 0 else "up"
    return {"direction": word, "text": f"{last:%B} {word} {money(abs(diff), currency)}{pct} from {prev:%B}",
            "month": f"{last:%B}"}


def _top_value(result, cost_i, grouped) -> tuple[str, str] | None:
    """(dimension, the costliest named value) of the first grouped dimension, skipping 'Other' / '(N others)'."""
    for dim in ("subscription", "service", "resource_group", "resource"):
        if dim not in grouped:
            continue
        i = next(result.columns.index(c) for c in GROUP_DIMS[dim] if c in result.columns)
        rows = [r for r in result.rows if isinstance(r[i], str) and r[i] and not r[i].startswith("(")
                and r[i].lower() not in ("other", "others", "total")]
        if not rows:
            continue
        best = max(rows, key=lambda r: float(r[cost_i] or 0)) if cost_i is not None else rows[0]
        return dim, best[i]
    return None


def _follow_ups(scope: Scope, grouped: set, top, period: str | None, change: dict | None,
                months: dict | None, today: dt.date) -> list[dict]:
    """Next questions that fit the scope: one level down, or across; never a breakdown by what is already fixed."""
    level = scope.level
    subs = scope.values(SUBSCRIPTION_COLS)
    rgs = scope.values(RG_COLS)
    res = scope.values(RESOURCE_COLS)
    where = (subs[0] if len(subs) == 1 else f"these {len(subs)} subscriptions" if subs else
             rgs[0] if len(rgs) == 1 else res[0] if len(res) == 1 else "")
    span = f" for {period}" if period else ""
    whose = f"{where}'s cost" if where else "cost"
    service_fixed = scope.has(SERVICE_COLS)
    out: list[dict] = []

    def add(label: str, message: str) -> None:
        if len(out) < MAX_FOLLOW_UPS and all(f["label"] != label for f in out):
            out.append({"label": label, "message": message})

    if level == "all":
        if top and top[0] == "subscription":
            add(f"{top[1]} by service", f"Break down {top[1]}'s cost by service{span}.")
        elif top and top[0] == "service":
            add(f"{top[1]} by subscription", f"Break down {top[1]} cost by subscription{span}.")
        if "subscription" not in grouped:
            add("Break down by subscription", f"Break down {whose} by subscription{span}.")
        if "service" not in grouped and not service_fixed:
            add("Break down by service", f"Break down {whose} by service{span}.")
        if change and "subscription" in grouped:
            add("Which subscription grew most?", "Which subscriptions' cost grew most from the month before to "
                f"{change['month']}?")
    elif level == "subscription":
        if "service" not in grouped and not service_fixed:
            add("Break down by service", f"Break down {whose} by service{span}.")
        if "resource_group" not in grouped:
            add("Break down by resource group", f"Break down {whose} by resource group{span}.")
    elif level == "resource_group":
        if "resource" not in grouped:
            add("Break down by resource", f"Break down {whose} by resource{span}.")
        if "service" not in grouped and not service_fixed:
            add("Break down by service", f"Break down {whose} by service{span}.")
    else:
        add("Daily trend, last 30 days", f"Show the daily cost trend for {where or 'it'} over the last 30 days.")
        add("Break down by meter", f"Break down {whose} by meter{span}.")

    if change and change["direction"] in ("up", "down"):
        verb = "drop" if change["direction"] == "down" else "rise"
        add(f"Why did {change['month']} {verb}?",
            f"Why did {whose} {verb} in {change['month']}? Compare it with the month before.")
    current = _month_start(today)
    if months is not None and current not in months:
        add(f"How is {current:%B} tracking?", f"How is {whose} tracking in {current:%B} so far, compared with "
            f"the same days last month?")
    if level == "all" and not (months and len(months) >= 6):
        add("Trend over the last 6 months", f"Show the monthly {whose} trend over the last 6 completed months.")
    return out


def _scope_warning(scope: Scope, question: str, subscriptions: list[str],
                   previous: list[str] | None) -> dict | None:
    """The user named a subscription (now, or in the scope still in force) but the query wasn't filtered to it."""
    named = mentioned_subscriptions(question, subscriptions)
    filtered = scope.values(SUBSCRIPTION_COLS)
    if scope.level != "all":
        missing = [s for s in named if filtered and s.lower() not in {f.lower() for f in filtered}]
        if missing:
            return _warn(f"You asked about {missing[0]}, but this query is filtered to {', '.join(filtered)}.",
                         missing[0])
        return None
    if named:
        return _warn(f"You asked about {named[0]}, but this query wasn't filtered to it.", named[0])
    if previous and len(subscriptions) > 1 and not WIDENING.search(question):
        return _warn(f"This answer covers all your subscriptions. Earlier you asked about {previous[0]}, but this "
                     "query wasn't filtered to it.", previous[0])
    return None


def _warn(text: str, sub: str) -> dict:
    return {"text": text, "action": {"label": f"Ask again for {sub}",
                                     "message": f"Answer my last question again, filtered to the subscription "
                                                f"{sub} only."}}


def next_subscriptions(card: Card | None, previous: list[str] | None) -> list[str] | None:
    """The subscription scope still in force after this answer (for the next card's warning)."""
    if card is None:
        return previous
    if card.scope_subscriptions:
        return card.scope_subscriptions
    return previous if card.warning else None


# ---------------------------------------------------------------- chart, table, CSV

def _x_label(v: Any, monthly: bool, one_year: bool) -> str:
    if isinstance(v, dt.datetime):
        if monthly:
            return f"{v:%b}" if one_year else f"{v:%b %Y}"
        return f"{v:%b} {v.day}"
    return str(v)


def _chart(result: QueryResult, visual: str | None, currency: str, monthly_hint: bool):
    """(SVG fallback chart dict, ChartSpec for the Plotly figure), or (None, None)."""
    if not visual:
        return None, None
    spec = chart_spec(result, visual, "")
    if spec is None or not spec.series:
        return None, None
    if spec.kind == "bar":
        names, values = next(iter(spec.series.values()))
        pairs = sorted(zip(names, values), key=lambda p: -(p[1] or 0))
        keep, rest = pairs[:MAX_BARS], pairs[MAX_BARS:]
        bars = [{"label": str(n), "value": round(float(v or 0), 2), "color": SERIES_COLORS[0]} for n, v in keep]
        if rest:
            bars.append({"label": f"{len(rest)} others", "value": round(sum(float(v or 0) for _, v in rest), 2),
                         "color": OTHER_COLOR})
        for b in bars:
            if b["label"].startswith("(") or b["label"] == "Other":
                b["color"] = OTHER_COLOR
        return {"kind": "bar", "bars": bars, "currency": currency}, spec
    xs = []
    for pts, _ in spec.series.values():
        for x in pts:
            if x not in xs:
                xs.append(x)
    if spec.x_is_time:
        xs.sort()
    times = [x for x in xs if isinstance(x, dt.datetime)]
    monthly = bool(times) and all(t.day == 1 and t.hour == 0 for t in times)
    one_year = len({t.year for t in times}) <= 1
    series = []
    for k, (name, (pts, ys)) in enumerate(spec.series.items()):
        lookup = dict(zip(pts, ys))
        color = OTHER_COLOR if name == "Other" else SERIES_COLORS[k % len(SERIES_COLORS)]
        series.append({"name": str(name), "color": color,
                       "values": [None if lookup.get(x) is None else round(float(lookup[x]), 2) for x in xs]})
    kind = "line" if spec.kind == "line" else ("stacked" if len(series) > 1 else "column")
    return {"kind": kind, "x": [_x_label(x, monthly, one_year) for x in xs], "series": series[:MAX_SERIES + 1],
            "currency": currency}, spec


def _cell(v: Any, money_col: bool, currency: str) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (int, float)):
        return money(float(v), currency) if money_col else (f"{v:,}" if isinstance(v, int) else f"{v:,.2f}")
    if isinstance(v, (list, dict)):
        return json.dumps(v, default=str)[:120]
    if isinstance(v, str) and (t := _as_time(v)):
        return t.strftime("%Y-%m-%d") if (t.hour, t.minute, t.second) == (0, 0, 0) else t.strftime("%Y-%m-%d %H:%M")
    return str(v)


def _table(result: QueryResult, currency: str) -> dict:
    cols, rows = result.columns, result.rows
    numeric = [bool(rows) and all(_is_number(r[i]) or r[i] is None for r in rows) for i in range(len(cols))]
    money_cols = [numeric[i] and any(w in c.lower() for w in ("cost", "total", "amount", "savings", "spend"))
                  for i, c in enumerate(cols)]
    shown = rows[:MAX_TABLE_ROWS]
    return {"columns": cols, "numeric": numeric,
            "rows": [[_cell(v, money_cols[i], currency) for i, v in enumerate(r)] for r in shown],
            "shown": len(shown), "total_rows": result.row_count}


def _csv(result: QueryResult, period: str | None) -> dict:
    def raw(v: Any) -> Any:
        if isinstance(v, (list, dict)):
            return json.dumps(v, default=str)
        return v
    stamp = re.sub(r"[^A-Za-z0-9]+", "-", period or "result").strip("-").lower()
    return {"filename": f"finops-{stamp}.csv", "columns": result.columns,
            "rows": [[raw(v) for v in r] for r in result.rows[:MAX_CSV_ROWS]],
            "capped": result.row_count > MAX_CSV_ROWS}

