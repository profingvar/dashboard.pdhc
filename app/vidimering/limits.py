"""The abnormal-value flag (plan D7) — asked of dashboard's OWN limit rule,
in this process (#1064; in record.pdhc this was an HTTP call to dashboard).

dashboard owns the limit rule (operator 2026-11-12, MDR class IIa: the
patient's CarePlan goal, else its PlanDefinition range —
app/dashboard/limits.py). The journal makes NO judgement of its own: `ask`
calls app/dashboard/limit_verdict.observation_limit (the HTTP door it once
sat behind went in #1064 step 6), so the IIa assessment covers ONE implementation and
this is the journal package's only call into it (B7).

It runs under the professional who opened the worklist (g.access_blob, their
bearer reaches request.pdhc for the CarePlans), so dashboard's patient gate
and spärr apply to that person exactly as on the door.

FAIL SAFE. Anything but a usable verdict on THE SAME VERSION is
`unavailable`: shown as "gränskontroll ej tillgänglig" and SORTED AS IF
ABNORMAL, never silently as normal, and asked again next time.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


TIMEOUT = 8.0
#: verdicts the journal can stand behind.
OUTSIDE = ("above", "below")
JUDGED_NORMAL = ("inside", "no_limit", "not_numeric")

STATUS_SV = {
    "above": "över gränsen", "below": "under gränsen", "inside": "inom gränsen",
    "no_limit": "ingen gräns satt för patienten", "not_numeric": "textvärde, jämförs inte",
    "unit_mismatch": "gränskontroll ej möjlig: enheten går inte att jämföra",
    "conflict": "gränskontroll ej möjlig: vårdplanerna anger olika gränser",
    "invalid_limit": "gränskontroll ej möjlig: gränsen är ogiltig",
    "unknown": "gränskontroll ej tillgänglig: vårdplanerna kunde inte läsas",
}
SOURCE_SV = {"care_plan_goal": "vårdplanens mål", "care_plan_range": "planens referensintervall"}
MSG_UNAVAILABLE = "gränskontroll ej tillgänglig"


@dataclass(frozen=True)
class Outcome:
    limit_state: str               # judged | unavailable
    priority: str                  # urgent | routine
    basis: dict


def classify(answer: Optional[dict], version: int, why_unavailable: str = "") -> Outcome:
    """Pure: the verdict (or None) -> what the task records."""
    lim = (answer or {}).get("limit") if isinstance(answer, dict) else None
    if not isinstance(lim, dict) or not isinstance(lim.get("status"), str):
        return Outcome("unavailable", "urgent",
                       {"status": "unavailable", "reason": why_unavailable or "no verdict"})
    if answer.get("version") != version:
        return Outcome("unavailable", "urgent",
                       {"status": "unavailable",
                        "reason": f"dashboard judged version {answer.get('version')!r}, "
                                  f"not {version}"})
    keep = ("status", "low", "high", "unit", "lowInclusive", "highInclusive", "sourceKind",
            "carePlanGuid", "planDefinitionName", "planDefinitionVersion", "limitKind",
            "setBy", "comparedValue", "reason")
    basis = {k: lim.get(k) for k in keep}
    basis.update(value=answer.get("value"), value_unit=answer.get("unit"))
    st = lim["status"]
    if st in OUTSIDE:
        return Outcome("judged", "urgent", basis)
    if st in JUDGED_NORMAL:
        return Outcome("judged", "routine", basis)
    # unknown, conflict, invalid_limit, unit_mismatch: dashboard could not
    # judge it. Not normal.
    return Outcome("unavailable", "urgent", basis)


def ask(observation_id: str, version: int, bearer: Optional[str]) -> Outcome:
    """`bearer` is kept for the signature record used; the in-process call
    runs under the request's own person and bearer."""
    if not bearer:
        return classify(None, version, "no bearer")
    from app.dashboard.limit_verdict import observation_limit
    try:
        ans = observation_limit(observation_id)
    except Exception as exc:  # noqa: BLE001 - fail safe, never "normal"
        return classify(None, version, f"limit check failed: {type(exc).__name__}")
    if ans.status != 200:
        return classify(None, version, f"limit {ans.status}")
    return classify(ans.body, version)


def describe(task) -> dict:
    """For the worklist: the words, the limit and its source."""
    b = task.limit_basis or {}
    st = b.get("status") if task.limit_state == "judged" else None
    if task.limit_state == "pending":
        text = MSG_UNAVAILABLE + " (ej kontrollerad än)"
    elif task.limit_state == "unavailable":
        text = STATUS_SV.get(b.get("status") or "", MSG_UNAVAILABLE)
        if not text.startswith("gränskontroll"):
            text = MSG_UNAVAILABLE
    else:
        text = STATUS_SV.get(st or "", st or "")
    rng = ""
    if b.get("low") is not None or b.get("high") is not None:
        lo = "" if b.get("low") is None else f"{b['low']:g}"
        hi = "" if b.get("high") is None else f"{b['high']:g}"
        rng = f"{lo}–{hi} {b.get('unit') or ''}".strip()
    return {"text": text, "range": rng,
            "source": SOURCE_SV.get(b.get("sourceKind") or "", ""),
            "plan": b.get("planDefinitionName") or "",
            "outside": task.limit_state == "judged" and st in OUTSIDE,
            "undetermined": task.limit_state != "judged"}
