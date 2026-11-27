"""The limit verdict for ONE observation (D7, MDR class IIa) — ONE implementation.

Lifted out of `routes/dashboard.record_observation_limit` (#1064 step 3) so
that the two callers share it:

  * the door `GET /dashboard/record/observations/<id>/limit` (record.pdhc's
    worklist until #1064 step 6 removes it, B12);
  * the journal's vidimering worklist, in this process
    (app/vidimering/limits.ask), now that the journal lives here.

The judgement itself stays in app/dashboard/limits.py; this function is the
gate around it, step for step as event_detail's: a basis, the cdr1 read scoped
to the caller's organisations, the patient gate on the observation's OWN
patient, spärr (a blocked point is the same 404 as a missing one). Only then
the limit, from the patient's CarePlans read with the caller's bearer.

Runs under `g.access_blob` (the person). It sets nothing on `g`: the route
copies `audit_patient` / `audit_payload` / `n_rows` into its own audit row.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

_NOT_FOUND = {"error": "not_found", "message": "no such observation in your scope"}


@dataclass
class LimitAnswer:
    status: int
    body: dict
    audit_patient: Optional[str] = None
    audit_payload: Optional[dict] = None
    n_rows: Optional[int] = None
    extra: dict = field(default_factory=dict)


def _refused(exc, patient=None) -> LimitAnswer:
    return LimitAnswer(exc.status, {"error": exc.code, "message": exc.reason},
                       audit_patient=patient, audit_payload={"refused": exc.code})


def observation_limit(observation_guid: str) -> LimitAnswer:
    from flask import g
    from app.auth import scope_org_guids
    from app.dashboard import limits as _limits
    from app.dashboard.access import (
        PatientAccessRefused, assert_patient_open, record_basis, resolve_basis)
    # sparr_state through the route module: the name its tests patch.
    from app.routes.dashboard import _org_lookup, _patient_limits, sparr_state
    from app.services import cdr1_client, ips_client
    from app.services.cdr1_client import (
        Cdr1NotConfigured, Cdr1ProjectionTooOld, Cdr1Unreachable)
    from app.services.role_guards import _is_admin

    blob = getattr(g, "access_blob", None)
    if resolve_basis(blob) is None:
        return _refused(PatientAccessRefused(
            "no_basis", "this service needs either a care relationship or "
                        "the secondary-use phase; the account holds neither"))
    orgs = list(scope_org_guids(blob) or ()) if isinstance(blob, dict) else []
    try:
        d = cdr1_client.build_client().observation_detail(
            observation_guid, orgs, is_admin=_is_admin())
    except Cdr1ProjectionTooOld as exc:
        return LimitAnswer(503, {"error": "upstream_projection_too_old", "message": str(exc)})
    except Cdr1NotConfigured as exc:
        return LimitAnswer(503, {"error": "cdr1_not_configured", "message": str(exc)})
    except Cdr1Unreachable as exc:
        return LimitAnswer(503, {"error": "cdr1_unreachable", "message": str(exc)})
    if d is None:
        return LimitAnswer(404, dict(_NOT_FOUND))
    patient = d.get("patient_guid")
    try:
        decision = assert_patient_open(patient, _org_lookup(patient))
    except PatientAccessRefused as exc:
        return _refused(exc, patient)
    record_basis(decision)
    try:
        sparr = sparr_state(patient)
    except PatientAccessRefused as exc:
        return _refused(exc, patient)
    if sparr.blocks:
        point = {"code": d.get("code"), "at": d.get("at"), "org_guid": d.get("org_guid"),
                 "observation_guid": d.get("observation_guid")}
        kept, _exposures = ips_client.filter_blocked_points([point], sparr.blocks)
        if not kept:
            return LimitAnswer(404, dict(_NOT_FOUND), audit_patient=patient)
    ctx = d.get("context") or {}
    code = d.get("code") or ""
    unavailable: list[str] = []
    verdict = _limits.evaluate(
        d.get("value"), d.get("unit"), ctx.get("transaction_guid"),
        _patient_limits(patient, unavailable), code_canonical=code,
        concept_guid=ips_client.concept_guid_from_canonical(code))
    return LimitAnswer(200, {
        "observation_guid": d.get("observation_guid"),
        "patient_guid": patient,
        "version": d.get("version"),
        "status": d.get("status"),
        "value": d.get("value"),
        "unit": d.get("unit"),
        "limit": _limits.wire(verdict),
        "unavailable": list(dict.fromkeys(unavailable)),
    }, audit_patient=patient, n_rows=1)
