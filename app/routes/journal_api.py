"""The journal's read API (#1064 step 3) — what record.pdhc reads for its
disclosures (extract PDF, EEHRxF exports) once the journal lives here.

GET only. Reached by a person's own session, or by record.pdhc ON BEHALF OF
the logged-in person (app/auth.ON_BEHALF_SERVICES: RECORD_DASHBOARD_KEY AND
that person's bearer; a key without a bearer admits nobody). Every route runs
the journal's D9 gate as that person and writes dashboard_audit
(app/journal/access.patient_route); spärr per post exactly as the page.

  GET /api/v1/journal/patients/<g>/encounters
        the vårdkontakter the person may read, newest first, in the shape of
        record's eehrxf/service.discharge_list (replaces journal.load there)
  GET /api/v1/journal/patients/<g>/encounters/<id>/export
        {encounter, view, notes:[{resource, view}], decisions:[...], hidden,
         emergency}; 404 unknown/voided, 403 spärr, 503 cdr/eps
        (replaces journal.encounter_export)
  GET /api/v1/journal/patients/<g>/vidimeringar?ref=Observation/<id>/_history/<n>
        (repeated, at most 500) -> {ref: Provenance R5} for exactly that
        version (replaces eehrxf/sources.vidimeringar)
  GET /api/v1/journal/patients/<g>/provenance   Bundle of Provenance
  GET /api/v1/journal/patients/<g>/tasks        Bundle of Task
  GET /api/v1/patient-extract/<g>
        pdhc.patient-extract/1 with the sections journal_events and
        vidimering_tasks, item for item as record's extract/record_part.py
        built them (replaces the local read in record_part, B5: unchanged,
        no spärr filter on the events — a legal question taken separately)

All DORMANT (503 journal_dormant) until a journal_cutover row exists; record
then names the journal as "inte tillgänglig" in its documents, never empty.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone

from flask import Blueprint, Response, g, jsonify, request

from app.journal import service
from app.journal.access import patient_route
from app.journal.models import (ACTIVITY_SV, CANCEL_REASON_SV, ROLE_SV, TASK_STATUS_SV,
                                JournalEvent, JournalTask, db)

bp = Blueprint("journal_api", __name__)

PUBLIC_BASE = "https://record.pdhc.se"     # canonical names (B3), not an address
EXTRACT_SCHEMA = "pdhc.patient-extract/1"
SERVICE = "dashboard.pdhc"
MAX_REFS = 500
_OBS_REF = re.compile(r"^Observation/[0-9A-Za-z.-]{1,64}/_history/[1-9][0-9]{0,5}$")


def _z(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _default(o):
    if isinstance(o, datetime):
        return _z(o)
    if isinstance(o, date):
        return o.isoformat()
    raise TypeError(type(o).__name__)


def _json(body, status: int = 200) -> Response:
    resp = Response(json.dumps(body, default=_default, ensure_ascii=False),
                    status=status, mimetype="application/json")
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _err(e: "service.JournalError"):
    g.audit_detail = dict(getattr(g, "audit_detail", None) or {}, refused=e.code)
    return jsonify({"error": e.code, "message": e.message}), e.status


def _actor():
    return service.actor_from(g.access_blob, g.access_decision)


def _load(patient_guid):
    try:
        return service.load(patient_guid, _actor()), None
    except service.JournalError as e:
        return None, e
    except service.cdr.NotConfigured as e:
        return None, service.JournalError(503, "cdr_not_configured", e.message)


@bp.get("/api/v1/journal/patients/<patient_guid>/encounters")
@patient_route("api_journal_encounters")
def encounters(patient_guid):
    view, err = _load(patient_guid)
    if err is not None:
        return _err(err)
    out = []
    for enc in view["encounters"]:
        if enc.get("voided") or not enc.get("current"):
            continue
        summ = enc["current"]["summary"]
        out.append({"encounter_id": enc["id"], "klass": summ.get("klass_sv") or summ.get("klass"),
                    "start": summ.get("start"), "end": summ.get("end"),
                    "reason": summ.get("text") or "", "notes": len(enc["notes"]),
                    "decisions": len(enc["decisions"]),
                    "status": enc["current"].get("status")})
    g.audit_detail = {"rows": len(out), "hidden": view.get("hidden_total", 0)}
    return _json({"patient_guid": patient_guid, "encounters": out,
                  "hidden": view.get("hidden_total", 0),
                  "emergency": bool(view.get("emergency"))})


@bp.get("/api/v1/journal/patients/<patient_guid>/encounters/<encounter_id>/export")
@patient_route("api_journal_encounter_export")
def encounter_export(patient_guid, encounter_id):
    import uuid as _u
    try:
        eid = str(_u.UUID(encounter_id))
    except ValueError:
        return _err(service.JournalError(404, "no_such_encounter",
                                         "Vårdkontakten finns inte i journalen för patienten."))
    try:
        ex = service.encounter_export(patient_guid, _actor(), eid)
    except service.JournalError as e:
        return _err(e)
    except service.cdr.NotConfigured as e:
        return _err(service.JournalError(503, "cdr_not_configured", e.message))
    g.audit_detail = {"encounter": eid, "notes": len(ex.notes), "decisions": len(ex.decisions),
                      "hidden": ex.hidden, "emergency": ex.emergency}
    return _json({"encounter": ex.encounter, "view": ex.view,
                  "notes": [{"resource": r, "view": v} for r, v in ex.notes],
                  "decisions": [{"resource": r, "view": v} for r, v in ex.decisions],
                  "hidden": ex.hidden, "emergency": ex.emergency})


@bp.get("/api/v1/journal/patients/<patient_guid>/vidimeringar")
@patient_route("api_journal_vidimeringar")
def vidimeringar(patient_guid):
    refs = [r.strip() for r in request.args.getlist("ref") if r and r.strip()]
    if len(refs) > MAX_REFS:
        return _err(service.JournalError(400, "too_many_refs",
                                         f"Högst {MAX_REFS} ref per anrop."))
    bad = [r for r in refs if not _OBS_REF.match(r)]
    if bad:
        return _err(service.JournalError(400, "bad_ref",
                                         "ref måste vara Observation/<id>/_history/<n>."))
    out = {}
    if refs:
        tasks = (JournalTask.query.filter(JournalTask.patient_guid == patient_guid,
                                          JournalTask.status == "completed",
                                          JournalTask.focus_ref.in_(sorted(set(refs)))).all())
        for t in tasks:
            ev = db.session.get(JournalEvent, t.vidimering_event_guid) \
                if t.vidimering_event_guid else None
            if ev is not None and ev.activity == "vidimerad":
                out[t.focus_ref] = ev.to_fhir(PUBLIC_BASE)
    g.audit_detail = {"asked": len(refs), "rows": len(out)}
    return _json(out)


@bp.get("/api/v1/journal/patients/<patient_guid>/provenance")
@patient_route("list_provenance")
def provenance(patient_guid):
    """The journal's events as FHIR R5 Provenance (JournalSignering).

    Not filtered by eps spärr: a Provenance carries no clinical content, only
    who did what to which version, and loggkontroll/the patient's rights need
    the complete list. The content stays behind the spärr in cdr1."""
    b = service.provenance_bundle(patient_guid, PUBLIC_BASE)
    g.audit_detail = {"rows": b["total"]}
    return _json(b)


@bp.get("/api/v1/journal/patients/<patient_guid>/tasks")
@patient_route("list_tasks")
def tasks(patient_guid):
    from app.vidimering import service as vidimering
    try:
        view = vidimering.for_patient(patient_guid, _actor())
    except service.JournalError as e:
        return _err(e)
    rows = [t["task"] for t in view["tasks"]]
    g.audit_detail = {"rows": len(rows), "hidden": sum(view["hidden"].values())}
    return _json({"resourceType": "Bundle", "type": "searchset", "total": len(rows),
                  "entry": [{"resource": t.to_fhir(PUBLIC_BASE)} for t in rows]})


# ---------------------------------------------------------------- the extract part

def journal_events(patient_guid: str) -> list[dict]:
    """One item per journal_provenance row, oldest first — record's
    record_part._journal_events, moved (only `author.service` now names the
    service that holds the journal)."""
    rows = (JournalEvent.query.filter(JournalEvent.patient_guid == patient_guid)
            .order_by(JournalEvent.recorded_at.asc(), JournalEvent.guid.asc()).all())
    out = []
    for e in rows:
        kind = "medicinskt beslut" if e.post_kind == "beslut" else {
            "Encounter": "vårdkontakt", "ClinicalImpression": "journalanteckning",
            "Observation": "svar"}.get(e.target_type, e.target_type)
        text = (f"{ACTIVITY_SV.get(e.activity, e.activity)}: {kind} version {e.target_version} "
                f"({e.target_ref}) av {e.agent_display or e.agent_user_guid}, "
                f"{ROLE_SV.get(e.agent_role, e.agent_role)}"
                + (f" vid {e.unit_name or e.unit_guid}" if e.unit_guid else ""))
        if e.agent_hsa_id:
            text += f", HSA-id {e.agent_hsa_id}"
        if e.second_factor_method:
            text += f"; inloggad med andra faktor ({e.second_factor_method})"
        if e.reason:
            text += f". Skäl: {e.reason}"
        out.append({
            "resource_type": "Provenance", "id": e.guid, "current_status": e.activity,
            "versions": [{
                "version": 1, "event_time": _z(e.recorded_at), "recorded_at": _z(e.recorded_at),
                "author": {"guid": e.agent_user_guid, "name": e.agent_display,
                           "role": e.agent_role, "service": SERVICE},
                "status": e.activity, "summary_sv": text, "fhir": e.to_fhir(PUBLIC_BASE),
            }],
        })
    return out


def vidimering_tasks(patient_guid: str) -> list[dict]:
    """#1056: one item per vidimering task — record_part._tasks, moved."""
    rows = (JournalTask.query.filter(JournalTask.patient_guid == patient_guid)
            .order_by(JournalTask.authored_on.asc(), JournalTask.guid.asc()).all())
    out = []
    for t in rows:
        snap = t.snapshot or {}
        text = (f"Svar att vidimera: {snap.get('term') or 'svar'} ({t.focus_ref}), "
                f"{TASK_STATUS_SV.get(t.status, t.status)}")
        if t.status == "completed":
            text += f" av {t.completed_by_display or t.completed_by_user_guid}"
        if t.status_reason:
            text += f": {CANCEL_REASON_SV.get(t.status_reason, t.status_reason)}"
        out.append({
            "resource_type": "Task", "id": t.guid, "current_status": t.status,
            "versions": [{
                "version": 1, "event_time": _z(t.authored_on),
                "recorded_at": _z(t.last_modified),
                "author": {"guid": None, "name": f"{SERVICE} (automatiskt)",
                           "role": None, "service": SERVICE},
                "status": t.status, "summary_sv": text, "fhir": t.to_fhir(PUBLIC_BASE),
            }],
        })
    return out


@bp.get("/api/v1/patient-extract/<patient_guid>")
@patient_route("patient_extract")
def patient_extract(patient_guid):
    sections = []
    events = journal_events(patient_guid)
    if events:
        sections.append({"key": "journal_events",
                         "title_sv": ("Journalens händelser: signeringar, vidimeringar, "
                                      "rättelser och makuleringar"),
                         "count": len(events), "items": events})
    tasks_ = vidimering_tasks(patient_guid)
    if tasks_:
        sections.append({"key": "vidimering_tasks",
                         "title_sv": "Vidimeringsuppgifter (svar att vidimera)",
                         "count": len(tasks_), "items": tasks_})
    g.audit_detail = {"journal_events": len(events), "vidimering_tasks": len(tasks_)}
    return _json({
        "schema": EXTRACT_SCHEMA, "service": SERVICE, "patient_guid": patient_guid,
        "generated_at": _z(datetime.now(timezone.utc)), "complete": True,
        "sections": sections,
        "notes": ["Journalposternas och svarens innehåll, med alla versioner, finns i "
                  "cdr1:s del; här står journalens egna händelser om dem och "
                  "vidimeringsuppgifterna."],
    })
