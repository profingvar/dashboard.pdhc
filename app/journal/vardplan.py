"""Vårdplansnotering — a journal note about the patient's care plan (#1065 step 8).

A care-plan note is a ClinicalImpression in cdr1, written through cdr's record
door exactly like a journal note, and told apart by `post_kind = 'vardplan'`
on every event of it (migration jrnl1065a). Same rules as a note: on a
vårdkontakt (D2, C1), written by a läkare or sjuksköterska at the patient's
unit, signed with a second factor (D4), corrected and voided only by the
author or an SU, spärr per reader via eps. So Rule 24 and spärr apply with no
new code.

THE CARE PLAN lives in request.pdhc (it owns the patient's CarePlan; plan.pdhc
owns only the templates; cdr1 has none). The note names it LOGICALLY in
supportingInfo:

    {"identifier": {"system": "https://request.pdhc.se/fhir/CarePlan",
                    "value": "<care plan guid>"},
     "display": "<plan title> (aktiv vårdplan)"}

never `CarePlan/<id>`, which would resolve in cdr1 where nothing is (the same
reason as the decisions' Condition links, #984/#985). cdr1 takes such a body
through the door unchanged: cdr.pdhc tests/test_record_vardplan_1065.py.

THE PLANS OFFERED are the patient's ACTIVE CarePlans read from request with
the professional's own bearer (request takes no service key; its patient gate
applies). The server re-reads them on save and refuses a plan that is not
among them — the form is never trusted for which plans exist.

DICTATION: the text comes from the device's own dictation (the keyboard's
microphone on iPad/iPhone/Mac) into an ordinary text field. The page does NOT
use the browser's Web Speech API (Chrome sends the audio to a cloud service)
and no audio is stored (C5).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Optional

KIND = "vardplan"
CAREPLAN_SYSTEM = "https://request.pdhc.se/fhir/CarePlan"
DESCRIPTION = "Vårdplansnotering"
MAX_PLANS = 50

MSG_NO_PLAN = "Välj den vårdplan noteringen gäller."
MSG_NOT_ACTIVE = ("Vårdplanen är inte en aktiv vårdplan för patienten i request.pdhc "
                  "(den kan ha avslutats). Ladda om sidan och välj igen.")


@dataclass
class Plans:
    plans: list = field(default_factory=list)    # [{guid, title, period_start}]
    error: str = ""


def _title(cp: dict) -> str:
    from app.services.request_client import _plan_definition_meta
    name, version = _plan_definition_meta(cp)
    t = name or "Vårdplan utan namn"
    return f"{t} (version {version})" if version else t


def active_care_plans(patient: str) -> Plans:
    """The patient's ACTIVE CarePlans from request.pdhc, read with the
    caller's bearer. A failure is NAMED (`error`), never an empty list."""
    from app.services import request_client
    try:
        rows = request_client.build_client().fetch_care_plans(patient, status="active",
                                                              limit=MAX_PLANS)
    except request_client.RequestNotConfigured:
        return Plans(error="request.pdhc är inte konfigurerad (REQUEST_BASE_URL saknas); "
                           "vårdplanerna kan inte visas.")
    except request_client.RequestUnreachable as e:
        code = getattr(e, "status_code", None)
        return Plans(error="Vårdplanerna kunde inte läsas från request.pdhc"
                           + (f" (svar {code})" if code else " (inget svar)") + ".")
    out = []
    for cp in rows:
        guid = str(cp.get("care_plan_guid") or cp.get("guid") or "").strip().lower()
        if not guid or (cp.get("status") or "active") != "active" \
                or str(cp.get("patient_guid") or patient).lower() != patient.lower():
            continue
        out.append({"guid": guid, "title": _title(cp),
                    "period_start": cp.get("period_start")})
    return Plans(plans=out)


def chosen_plan(form, patient: str) -> dict:
    """The plan named in the form, re-checked against request. Raises
    ValueError(message) or LookupError(message) (request did not answer)."""
    raw = (form.get("care_plan_guid") or "").strip()
    try:
        guid = str(uuid.UUID(raw))
    except ValueError:
        raise ValueError(MSG_NO_PLAN)
    p = active_care_plans(patient)
    if p.error:
        raise LookupError(p.error)
    for cp in p.plans:
        if cp["guid"] == guid:
            return cp
    raise ValueError(MSG_NOT_ACTIVE)


def body(note: dict, plan: dict) -> dict:
    """A journal note's body (service.note_body) made a care-plan note."""
    out = dict(note)
    out["description"] = DESCRIPTION
    out["supportingInfo"] = [{"identifier": {"system": CAREPLAN_SYSTEM, "value": plan["guid"]},
                              "display": f"{plan['title']} (aktiv vårdplan)"}]
    # #1093: also bind via basedOn so cdr stores care_plan_guid (one spine).
    out["basedOn"] = [b for b in (out.get("basedOn") or [])
                      if "CarePlan/" not in ((b or {}).get("reference") or "")]
    out["basedOn"].append({"reference": f"CarePlan/{plan['guid']}"})
    return out


def care_plan_of(resource: dict) -> Optional[dict]:
    """{guid, display} of the care plan the note names, or None."""
    for si in resource.get("supportingInfo") or []:
        ident = (si or {}).get("identifier") or {}
        if ident.get("system") == CAREPLAN_SYSTEM and ident.get("value"):
            return {"guid": str(ident["value"]), "display": si.get("display") or ""}
    return None


def view(resource: dict) -> dict:
    return {"text": resource.get("summary") or "", "start": resource.get("effectiveDateTime"),
            "end": None, "care_plan": care_plan_of(resource)}
