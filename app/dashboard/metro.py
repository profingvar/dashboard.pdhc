"""The plan panel's metro map (operator 2026-12-02): every plan the patient has,
in ONE time diagram. A plan is a line; each ACTION of it (a PlanDefinition
activity, frozen in the order's snapshot) is a track along that line, with a
station at every time it happens. Hovering a station lists the transactions
that action asks for.

Pure functions, no I/O, so the timing rules are tested on their own.

TIMING, as plan.pdhc stores it on an activity (snapshot fields):

    timing_type            "once" | "repeat" (blank: repeat when a period is set)
    timing_frequency       events per period (default 1)
    timing_period(+_unit)  the period
    timing_bounds_mode     "count" (timing_bounds_count events) or
                           "duration" (timing_bounds_duration_value/_unit)
    duration_value/_unit   how long ONE event takes (not when it happens)

Every action starts at the plan's T0: the snapshot has no per-action offset.
A repeat with no bound runs to the plan's end, else is shown OPEN_DAYS ahead
and reported as having no end (`count` None).

T0 is the order's `period_start`. On production every order so far has none,
so the map falls back to the date the order was placed and the panel SAYS so
("startdatum saknas — räknat från beställningsdagen"). That fallback is for
placing stations on this map only; `PlanItem` states and T+ elsewhere still
use `period_start` alone.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from app.dashboard.dto import PlanAction, PlanTransaction

#: Seconds per unit (UCUM-ish codes plan.pdhc uses). A month is 30 days and a
#: year 365: the map places stations, it does not compute ages.
UNIT_SECONDS = {"s": 1, "min": 60, "h": 3600, "d": 86400, "wk": 7 * 86400,
                "mo": 30 * 86400, "a": 365 * 86400}
UNIT_SV = {"s": "s", "min": "min", "h": "tim", "d": "dygn", "wk": "vecka",
           "mo": "månad", "a": "år"}
UNIT_SV_PLURAL = {"s": "s", "min": "min", "h": "timmar", "d": "dygn", "wk": "veckor",
                  "mo": "månader", "a": "år"}
#: More stations than this on one track are drawn as a band with a count.
MAX_STATIONS = 40
#: How far an open-ended repeat is drawn when the plan has no end.
OPEN_DAYS = 90


def parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def _span(value: Any, unit: Any) -> timedelta | None:
    n, sec = _num(value), UNIT_SECONDS.get(str(unit or "").strip())
    return timedelta(seconds=n * sec) if n and sec else None


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def timing_text(a: Mapping) -> str:
    """The action's timing in plain Swedish, e.g. "4 gånger per tim, 400 gånger"."""
    kind = (a.get("timing_type") or "").strip()
    period = _num(a.get("timing_period"))
    unit = UNIT_SV.get(str(a.get("timing_period_unit") or ""), a.get("timing_period_unit") or "")
    if kind == "once" or (not kind and not period):
        return "en gång"
    freq = int(_num(a.get("timing_frequency")) or 1)
    per = f"per {unit}" if period in (None, 1.0) else f"per {period:g} {unit}"
    out = f"{freq} gång{'er' if freq != 1 else ''} {per}"
    mode = (a.get("timing_bounds_mode") or "").strip()
    if mode == "count" and _num(a.get("timing_bounds_count")):
        out += f", {int(_num(a.get('timing_bounds_count')))} gånger"
    elif mode == "duration":
        d = _num(a.get("timing_bounds_duration_value"))
        unit_code = str(a.get("timing_bounds_duration_unit") or "")
        du = (UNIT_SV if d == 1 else UNIT_SV_PLURAL).get(unit_code, unit_code)
        if d:
            out += f", i {d:g} {du}"
    return out


def schedule(a: Mapping, t0: datetime, plan_end: datetime | None = None
             ) -> tuple[datetime, datetime, int | None, list[datetime] | None]:
    """(first, last, count, occurrences|None). occurrences is None when there
    are more than MAX_STATIONS (draw a band); count is None for no end."""
    kind = (a.get("timing_type") or "").strip()
    period = _span(a.get("timing_period"), a.get("timing_period_unit"))
    if kind == "once" or period is None:
        return t0, t0, 1, [t0]
    freq = _num(a.get("timing_frequency")) or 1.0
    step = period / freq
    mode = (a.get("timing_bounds_mode") or "").strip()
    count: int | None = None
    if mode == "count" and _num(a.get("timing_bounds_count")):
        count = int(_num(a.get("timing_bounds_count")))
    elif mode == "duration":
        bound = _span(a.get("timing_bounds_duration_value"), a.get("timing_bounds_duration_unit"))
        if bound is not None:
            count = int(bound / step) + 1
    if count is None and plan_end is not None and plan_end > t0:
        count = int((plan_end - t0) / step) + 1
    shown = count if count is not None else int(timedelta(days=OPEN_DAYS) / step) + 1
    last = t0 + step * (shown - 1)
    occ = [t0 + step * i for i in range(shown)] if shown <= MAX_STATIONS else None
    return t0, last, count, occ


def _tx(t: Mapping) -> PlanTransaction:
    return PlanTransaction(
        transaction_guid=str(t.get("guid") or t.get("transaction_guid") or "") or None,
        name=(t.get("concept_display_text") or t.get("concept_name")
              or t.get("concept_guid") or "—"),
        unit=t.get("unit") or t.get("concept_unit_name") or None,
        range_min=t.get("range_min") if t.get("range_min") is not None else t.get("recommended_range_min"),
        range_max=t.get("range_max") if t.get("range_max") is not None else t.get("recommended_range_max"),
        requirement_type=t.get("requirement_type") or None,
        response_type_name=t.get("response_type_name") or None,
    )


def actions(snapshot: Mapping, t0: datetime | None,
            plan_end: datetime | None = None) -> tuple[PlanAction, ...]:
    """The snapshot's activities as placed actions, in the plan's own order.
    Without a T0 the actions are still listed, with no times."""
    out = []
    acts = [a for a in (snapshot.get("activities") or []) if isinstance(a, Mapping)]
    acts.sort(key=lambda a: (int(_num(a.get("sort_order")) or 0)
                             if str(a.get("sort_order") or "0").lstrip("-").isdigit() else 0))
    for a in acts:
        txs = tuple(_tx(t) for t in (a.get("transactions") or []) if isinstance(t, Mapping))
        txs = tuple(sorted(txs, key=lambda t: t.name))
        common = dict(guid=str(a.get("guid") or a.get("activity_guid") or "") or None,
                      title=a.get("title") or "Namnlös åtgärd",
                      sort_order=int(_num(a.get("sort_order")) or 0),
                      timing_text=timing_text(a), transactions=txs)
        if t0 is None:
            out.append(PlanAction(**common))
            continue
        first, last, count, occ = schedule(a, t0, plan_end)
        out.append(PlanAction(**common, first_at=_iso(first), last_at=_iso(last),
                              count=count, dense=occ is None,
                              occurrences=tuple(_iso(x) for x in occ or ())))
    return tuple(out)
