"""Clinical Note on the patient view (T-0014).

    GET  /dashboard/patients/<guid>/clinical-notes   the list + ongoing CarePlans
    POST /dashboard/patients/<guid>/clinical-notes   write a SPONTANEOUS note

WHO (operator 2026-12-30): any professional who may read the patient's data,
whatever their role. So the gate is the dashboard's patient gate WITHOUT its
physician/nurse requirement (`any_professional=True`): care relationship +
the patient in the caller's organisations + spärr, all fail closed. Writing
and reading both need the CARE basis: secondary use (analysis) gets 403 on
both, as it does on the journal (app/auth._is_journal_path).

THE WRITE goes through cdr1's record door with dashboard's own write key
(app/journal/cdr.py). The care plan is re-read from request.pdhc on save; the
form is never trusted for which plans are ongoing.

THE LOG: a `clinical_note_attempt` row in dashboard_audit BEFORE the write (no
row, no write), then the outcome row. Guids and lengths only: never the text,
and never the header, which is free text too.

The client may send `note_id`, the new Observation's id. A retry after a lost
answer then meets cdr1's 409 instead of storing the note twice.
"""
from __future__ import annotations

import uuid

from flask import Blueprint, current_app, g, jsonify, request

from app.dashboard.access import (
    PatientAccessRefused, dashboard_patient_read, refusal_response, sparr_state)
from app.journal import cdr
from app.journal.access import affiliations, user_label
from app.routes import dashboard as _dash
from app.services import admin_attest, cdr1_client, clinical_note, ips_client
from app.services.audit import _write_audit_row
from app.services.csrf import csrf_valid

bp = Blueprint("clinical_notes", __name__, url_prefix="/dashboard")

_PAGE = 50


class Refused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


@bp.errorhandler(PatientAccessRefused)
def _access_refused(exc):
    _audit(refused=exc.code)
    return refusal_response(exc)


def _org_lookup(guid: str):
    return _dash._org_lookup(guid)      # late: the name its tests patch


def _audit(**fields) -> None:
    snap = dict(getattr(g, "_audit_payload_snapshot", None) or {})
    snap.update(fields)
    g._audit_payload_snapshot = snap


def _admin_reason() -> str | None:
    """An SU acts outside their own units: break-glass (B-10), so an attested
    reason is required and logged. None for everyone else."""
    if not g.access_decision.unrestricted:
        return None
    reason = admin_attest.session_reason()
    if not reason:
        g._audit_event_type = "admin_override_required"
        raise Refused(428, "ADMIN_READ_REASON_REQUIRED",
                      "Ange skäl för administratörsåtkomst på startsidan (Välj patient) först.")
    g._audit_event_type = "admin_override"
    g._audit_admin_justification = reason
    return reason


def _json(body: dict, status: int = 200):
    resp = jsonify(body)
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------- the list

def _care_plans(guid: str, unavailable: list[str]):
    """(ongoing [{guid,title,periodStart}] or None when unknown, guid->title)."""
    from app.journal.vardplan import _title
    from app.services import request_client
    try:
        rows = request_client.build_client().fetch_care_plans(guid)
    except Exception as exc:  # noqa: BLE001 - a named gap, not the panel
        unavailable.append(f"request:{type(exc).__name__}")
        return None, {}
    ongoing, titles = [], {}
    for cp in rows:
        cg = str(cp.get("care_plan_guid") or cp.get("guid") or "").strip().lower()
        if not cg or str(cp.get("patient_guid") or guid).lower() != guid.lower():
            continue
        titles[cg] = _title(cp)
        if cp.get("status") == "active":
            ongoing.append({"guid": cg, "title": titles[cg],
                            "periodStart": cp.get("period_start")})
    return ongoing, titles


def _note_of(client, point: dict, orgs, admin: bool, reason) -> dict | None:
    if "clinical_note" in point:
        return point["clinical_note"]
    # A cdr1 that predates T-0013 sends no metadata on the point.
    d = client.observation_detail(point["observation_guid"], orgs, is_admin=admin,
                                  reason=reason)
    return clinical_note.describe((d or {}).get("raw_fhir"))


@bp.get("/patients/<guid>/clinical-notes")
@dashboard_patient_read(org_lookup=_org_lookup, any_professional=True)
def list_notes(guid: str):
    if g.access_decision.basis != "care":
        _audit(refused="care_basis_required")
        return _json({"error": "care_basis_required", "message": (
            "Clinical Notes läses bara i vården; sekundäranvändning ger ingen läsrätt.")}, 403)
    try:
        reason = _admin_reason()
    except Refused as e:
        return _json({"error": e.code, "message": e.message}, e.status)
    decision = g.access_decision
    orgs, admin = list(decision.caller_org_guids), decision.unrestricted
    sparr = sparr_state(guid)
    unavailable: list[str] = []
    client = cdr1_client.build_client()
    notes, exposures, cursor, known = [], [], None, True
    try:
        page = client.patient_events(
            guid, orgs, is_admin=admin, reason=reason, limit=_PAGE,
            cursor=request.args.get("cursor") or None,
            codes=list(clinical_note.CANONICAL_CODES))
        # Spärr first: nothing about a blocked note may be read or counted.
        points, exposures = ips_client.filter_blocked_points(page["points"], sparr.blocks)
        found = [(p, _note_of(client, p, orgs, admin, reason)) for p in points]
        notes = [(p, n) for p, n in found if n]
        cursor = page["next_cursor"]
    except cdr1_client.Cdr1BadCursor as exc:
        return _json({"error": "invalid_cursor", "message": str(exc)}, 400)
    except cdr1_client.Cdr1EventsError as exc:
        known, notes, exposures = False, [], []
        unavailable.append(f"cdr1:{type(exc).__name__}")

    ongoing, titles = _care_plans(guid, unavailable)
    units = {a["care_unit_guid"]: a["care_unit_name"] for a in affiliations(g.access_blob)}
    rows = []
    for p, n in notes:
        org = n.get("author_org_guid") or p.get("org_guid")
        plan = n.get("care_plan_guid") or p.get("care_plan_guid")
        rows.append({
            "observationGuid": p["observation_guid"], "at": p.get("at"),
            "header": n.get("header") or clinical_note.CONCEPT_NAME,
            "text": p.get("value_string") or "", "origin": n.get("origin"),
            "author": (n.get("author") or {}).get("display"),
            "authorType": (n.get("author") or {}).get("type"),
            "orgGuid": org, "orgName": units.get(str(org or "").lower()),
            "carePlanGuid": plan, "carePlanTitle": titles.get(str(plan or "").lower()),
            "dataOrigin": p.get("data_origin")})
    g._audit_n_rows = len(rows)
    if exposures:
        from app.routes.charts import _lift_exposure_audit
        _audit(sparr_lift=_lift_exposure_audit(exposures))
    return _json({
        "notes": rows, "notesKnown": known, "nextCursor": cursor,
        "carePlans": ongoing or [], "carePlansKnown": ongoing is not None,
        "canCreate": True,          # the care basis, checked above
        "unavailable": unavailable,
        "hasBlockedSources": ips_client.has_any_active_block(sparr.blocks),
        "sparrChecked": sparr.checked})


# ---------------------------------------------------------------- the write

def _units(guid: str) -> tuple[dict, str]:
    """(the caller's acting affiliation, the PATIENT's care unit), from eps.
    The unit both share when there is one; it decides who vidimerar."""
    from app.services import invite_client as ic
    try:
        listed = [u["guid"] for u in ic.patient_units(guid)]
    except ic.InviteError as exc:
        if exc.status == 404:
            raise Refused(404, "patient_not_found", "Patienten finns inte i "
                          "patientregistret (eps), eller ligger utanför din behörighet.")
        raise Refused(503, "undetermined", "Patientens vårdenhet kunde inte fastställas "
                      "(eps svarade inte). Ingenting har sparats.")
    if not listed:
        raise Refused(409, "no_care_unit", "Patienten är inte listad vid någon vårdenhet, "
                      "så anteckningen kan inte sparas.")
    active = str(g.access_blob.get("active_affiliation_guid") or "")
    current = {str(a.get("care_unit_guid") or "").lower()
               for a in g.access_blob.get("affiliations") or []
               if active and a.get("affiliation_guid") == active}
    affs = sorted(affiliations(g.access_blob),
                  key=lambda a: a["care_unit_guid"] not in current)
    shared = next((a for a in affs if a["care_unit_guid"] in listed), None)
    if shared:
        return shared, shared["care_unit_guid"]
    if affs:
        return affs[0], listed[0]
    # an SU with no affiliation of their own acts at the patient's unit
    return {"care_unit_guid": listed[0], "care_unit_name": None,
            "role": "su_admin"}, listed[0]


def _chosen_plan(guid: str) -> dict:
    from app.journal import vardplan
    try:
        return vardplan.chosen_plan(request.form, guid)
    except ValueError as exc:
        raise Refused(422, "care_plan", str(exc))
    except LookupError as exc:
        raise Refused(503, "request_unavailable", str(exc))


def _guid(raw) -> str | None:
    try:
        return str(uuid.UUID(str(raw)))
    except ValueError:
        return None


def _create(guid: str) -> dict:
    if not csrf_valid():
        raise Refused(400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    if g.access_decision.basis != "care":
        raise Refused(403, "care_basis_required", "En Clinical Note skrivs i vården, "
                      "inte vid sekundäranvändning.")
    patient = _guid(guid)
    if not patient:
        raise Refused(404, "patient_not_found", "Patienten finns inte.")
    try:
        text = clinical_note.clean_text(request.form.get("text"))
        header = clinical_note.clean_header(request.form.get("note_header"))
    except clinical_note.NoteInvalid as exc:
        raise Refused(422, exc.code, exc.message)
    note_id = str(uuid.uuid4())
    if request.form.get("note_id"):
        note_id = _guid(request.form["note_id"])
        if not note_id:
            raise Refused(422, "note_id", "Ogiltigt id för anteckningen. Ladda om sidan.")
    _admin_reason()
    sparr = sparr_state(patient)
    aff, patient_unit = _units(patient)
    unit = aff["care_unit_guid"]
    if {unit, patient_unit} & {str(b).lower()
                               for b in ips_client.blocked_clinic_ids(sparr.blocks)}:
        raise Refused(403, "sparr", "Vårdenhetens uppgifter är spärrade för patienten; "
                      "anteckningen skulle inte kunna läsas här och sparas därför inte.")
    plan = _chosen_plan(patient)

    blob = g.access_blob
    body = clinical_note.build_observation(
        observation_guid=note_id, patient_guid=patient, care_plan_guid=plan["guid"],
        text=text, header=header, author_guid=str(blob.get("user_guid") or ""),
        author_name=user_label(blob), unit_guid=unit, unit_name=aff.get("care_unit_name"))
    _audit(clinical_note={"observation": note_id, "care_plan": plan["guid"],
                          "origin": "spontaneous", "author_unit": unit,
                          "patient_unit": patient_unit, "text_length": len(text),
                          "header_length": len(header)})
    g._audit_event_type = "clinical_note_attempt"
    if not _write_audit_row(status=0, n_rows=None):
        raise Refused(503, "audit_failed", "Åtgärden kunde inte loggas och utfördes "
                      "därför inte. Försök igen.")
    # The attempt row holds an SU's reason. Dropped now, or a failed OUTCOME
    # row would answer "nothing was done" about a note that is stored.
    g._audit_admin_justification = None
    try:
        written = cdr.create("Observation", body, operator=str(blob.get("user_guid") or ""),
                             role=aff.get("role") or "", patient_unit=patient_unit,
                             author_unit=unit, session_id=blob.get("session_id"))
    except cdr.Refused as exc:
        # cdr's own text is not logged: only its status.
        current_app.logger.warning("clinical note refused by cdr1: %s", exc.status)
        _audit(cdr_status=exc.status)
        if exc.status == 409:
            raise Refused(409, "already_saved", "Anteckningen är redan sparad.")
        raise Refused(502, "cdr_refused", f"cdr1 tog inte emot anteckningen (svar "
                      f"{exc.status}). Den är inte sparad. Kontakta driften om felet består.")
    except cdr.NotConfigured as exc:
        raise Refused(503, "not_configured", exc.message)
    except cdr.CdrError:
        raise Refused(503, "cdr_unavailable", "cdr1 svarade inte, så det är okänt om "
                      "anteckningen sparades. Tryck Spara igen: den sparas inte dubbelt.")
    return {"observationGuid": written.id, "version": written.version,
            "carePlanGuid": plan["guid"]}


@bp.post("/patients/<guid>/clinical-notes")
@dashboard_patient_read(org_lookup=_org_lookup, any_professional=True)
def create_note(guid: str):
    try:
        out = _create(guid)
    except (Refused, PatientAccessRefused) as exc:
        if getattr(g, "_audit_event_type", None) != "admin_override_required":
            g._audit_event_type = "clinical_note_refused"
        _audit(refused=exc.code)
        message = exc.message if isinstance(exc, Refused) else exc.reason
        return _json({"error": exc.code, "message": message}, exc.status)
    g._audit_event_type = "clinical_note_create"
    g._audit_n_rows = 1
    return _json(out, 201)
