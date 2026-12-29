"""The journal's pages and write routes (#1064; moved from record.pdhc's
routes/journal.py and the journal part of routes/views.py, #1055-#1057).

  GET  /journal/patient/<g>                                     the journal page
  POST /journal/patient/<g>/vardkontakt                         new vårdkontakt
  POST /journal/patient/<g>/vardkontakt/<id>/anteckning         new note on it (D2)
  GET  /journal/patient/<g>/vardplan[?vardkontakt=<id>]         care-plan note form (#1065):
                                                                an ongoing vårdkontakt or a
                                                                new one in the same step (C1)
  POST /journal/patient/<g>/vardplan                            new care-plan note (+ encounter)
  GET  /journal/patient/<g>/vardkontakt/<id>/vardplan           the form, <id> preselected
  POST /journal/patient/<g>/vardkontakt/<id>/vardplan           new care-plan note on <id>
  POST /journal/patient/<g>/vardkontakt/<id>/beslut             new medical decision
  POST /journal/patient/<g>/beslut/<id>/bestall                 draft order in request
  POST /journal/patient/<g>/<vardkontakt|anteckning|beslut>/<id>/<signera|kontrasignera|
                                              ratta|makulera|felregistrera>

Every route: dormant until a journal_cutover row exists; the front door
(app/auth._is_journal_path: care-delivery only); the D9 gate and the
dashboard_audit rows (app/journal/access.patient_route). Every POST also
checks CSRF (app/services/csrf.py) and writes `journal_attempt` BEFORE it
runs and `journal_write` / `journal_refused` after.
"""
from __future__ import annotations

import uuid

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from app.journal import service
from app.journal.access import patient_route
from app.journal.models import ACTIVITY_SV
from app.services.csrf import csrf_valid

bp = Blueprint("journal", __name__)


def _guid(raw: str):
    try:
        return str(uuid.UUID(str(raw)))
    except (ValueError, TypeError):
        return None


def _refused(patient_guid: str, status: int, code: str, message: str, partial: bool = False):
    g.audit_detail = dict(getattr(g, "audit_detail", None) or {}, refused=code)
    return render_template("journal/journal_message.html", patient_guid=patient_guid,
                           message=message, code=code, partial=partial), status


def _done(patient_guid: str, ev, text: str):
    g.audit_detail = dict(getattr(g, "audit_detail", None) or {},
                          activity=ev.activity, target=ev.target_ref, event=ev.guid)
    flash(text)
    return redirect(url_for("journal.patient_page", patient_guid=patient_guid,
                            _anchor=f"post-{ev.target_id}"), code=303)


def _actor():
    return service.actor_from(g.access_blob, g.access_decision)


# ---------------------------------------------------------------- the page

@bp.get("/journal/patient/<patient_guid>")
@patient_route("open_journal")
def patient_page(patient_guid):
    actor = _actor()
    jview, jerror = None, None
    try:
        jview = service.load(patient_guid, actor)
    except service.JournalError as e:
        jerror = e
    except service.cdr.NotConfigured as e:
        jerror = service.JournalError(503, "cdr_not_configured", e.message)
    from app.vidimering import service as vidimering
    vview, verror = None, None
    try:
        vview = vidimering.for_patient(patient_guid, actor)
    except service.JournalError as e:
        verror = e
    trace = _trace(patient_guid, actor, jview, vview)
    g.audit_detail = {}
    if jview is not None:
        g.audit_detail.update(decisions=len(jview.get("decisions") or []),
                              journal_posts=jview["posts"],
                              journal_hidden=jview.get("hidden_total", 0),
                              journal_emergency=bool(jview.get("emergency")))
    else:
        g.audit_detail["journal"] = jerror.code
    if vview is not None:
        g.audit_detail["tasks_listed"] = len(vview["tasks"])
    from flask import current_app
    record_url = str(current_app.config.get("RECORD_URL") or "").rstrip("/")
    # #1093 inkrement 2: plan titles for the plan-centred timeline (and the
    # vårdkontakt plan picker). A request.pdhc failure is tolerated — lanes
    # then show the plan guid's absence, the page still renders.
    from app.journal import vardplan
    plans = vardplan.Plans()
    try:
        plans = vardplan.active_care_plans(patient_guid)
    except Exception:                       # the timeline must render even if request.pdhc is down
        pass
    plan_titles = {p["guid"]: p for p in plans.plans}
    # #1093 inkrement 3: the "Att göra"-raden, from data already loaded.
    todo = service.todo_counts(jview, vview, trace.get("orders"))
    # #1104: who among the next-of-kin may read this patient (fail-soft, like plans).
    from app.journal import anhoriga as _anhoriga
    try:
        anh = _anhoriga.load(patient_guid)
    except Exception:
        anh = _anhoriga.AnhorigaView(error="unavailable")
    return render_template("journal/patient.html", patient_guid=patient_guid,
                           record_url=record_url,
                           address_roles=_address_roles() if actor.writes else [],
                           decision=g.access_decision, journal=jview, journal_error=jerror,
                           actor=actor, classes=service.ENCOUNTER_CLASS, plans=plans,
                           plan_titles=plan_titles, todo=todo,
                           vidimering=vview, vidimering_error=verror, trace=trace,
                           anhoriga=anh)


@bp.post("/journal/patient/<patient_guid>/anhoriga/<grant_guid>/revoke")
@patient_route("anhoriga_revoke", write=True)
def anhoriga_revoke(patient_guid, grant_guid):
    """#1104: a professional at the patient's unit withdraws a next-of-kin
    read grant ("dra in för vården"). eps re-applies the same unit gate."""
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf",
                        "Formuläret har gått ut. Ladda om sidan.")
    from app.journal import anhoriga
    ok, err = anhoriga.revoke(patient_guid, grant_guid)
    if ok:
        flash("Läsrätten är indragen. Den närstående kan inte längre läsa journalen.")
    else:
        flash("Kunde inte dra in läsrätten just nu. Försök igen.")
    return redirect(url_for("journal.patient_page",
                            patient_guid=patient_guid) + "#anhoriga")


@bp.post("/journal/patient/<patient_guid>/careplan/<careplan_guid>/end")
@patient_route("careplan_end", write=True)
def careplan_end(patient_guid, careplan_guid):
    """#1109: care ends + archives a vårdplan. request.pdhc sets a terminal
    CarePlan.status and revokes the plan's still-open ServiceRequests, so the
    patient's open tasks close and it leaves the active list. Nothing in the
    CDR is touched — every mätvärde stays (append-only) and keeps showing."""
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf",
                        "Formuläret har gått ut. Ladda om sidan.")
    status = (request.form.get("status") or "completed").strip()
    if status not in ("completed", "revoked"):
        status = "completed"
    from app.services import request_client
    from app.services.request_client import RequestClientError
    label = "avslutad" if status == "completed" else "återkallad"
    try:
        request_client.build_client().end_care_plan(careplan_guid, status=status)
        flash(f"Vårdplanen är {label}. Öppna uppgifter är stängda; alla "
              "mätvärden finns kvar i CDR och visas här.")
    except RequestClientError as e:
        if getattr(e, "status_code", None) == 409:
            flash("Vårdplanen var redan avslutad.")
        else:
            flash("Kunde inte avsluta vårdplanen just nu. Försök igen.")
    return redirect(url_for("journal.patient_page",
                            patient_guid=patient_guid) + "#vardplaner")


def _trace(patient_guid, actor, jview, vview) -> dict:
    """#1057: traceability both ways, read from the stored resources.

    decision -> underlag      its supportingInfo/finding refs (cdr1), each
                              result joined to its vidimering task
    decision -> orders        request's orders whose supportingInfo names it
    result   -> decisions     the loaded decisions whose refs name that
                              result VERSION
    """
    from app.journal import decision
    decisions = (jview or {}).get("decisions") or []
    tasks = {t["task"].focus_ref: t for t in (vview or {}).get("tasks") or []}
    cited_by: dict = {}
    for d in decisions:
        for ref, ver in (d.get("cites") or {}).items():
            cited_by.setdefault(ref, []).append({"id": d["id"], "version": ver,
                                                 "voided": bool(d["voided"])})
    out = {"may_decide": decision.may_decide(actor), "cited_by": cited_by, "tasks": tasks,
           "orders": {}, "orders_error": "", "plan_definitions": [], "pd_error": "",
           "options": {"results": [], "posts": []}}
    if decisions:
        o = decision.orders_citing_decisions(patient_guid)
        out["orders"], out["orders_error"] = o.by_decision, o.error
    if out["may_decide"] and jview is not None:
        out["options"] = service.underlag_options(patient_guid, actor, jview, vview)
        if any(d.get("signed_current") and not d["voided"] for d in decisions):
            out["plan_definitions"], out["pd_error"] = decision.plan_definitions()
    return out


# ---------------------------------------------------------------- writes

@bp.post("/journal/patient/<patient_guid>/vardkontakt")
@patient_route("journal_create_encounter", write=True)
def create_encounter(patient_guid):
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    try:
        ev = service.create_encounter(patient_guid, _actor(), g.access_blob, request.form)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    return _done(patient_guid, ev, "Vårdkontakten är registrerad (version 1, osignerad).")


@bp.post("/journal/patient/<patient_guid>/vardkontakt/<post_id>/anteckning")
@patient_route("journal_create_note", write=True)
def create_note(patient_guid, post_id):
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    pid = _guid(post_id)
    if pid is None:
        return _refused(patient_guid, 404, "no_post", "Posten finns inte.")
    try:
        ev = service.create_note(patient_guid, _actor(), g.access_blob, pid, request.form)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    _addressed(ev)
    return _done(patient_guid, ev, "Anteckningen är registrerad (version 1, osignerad).")


def _address_roles():
    """#1065 C3: the care roles in sso's role register (fail-safe: the three
    known ones, logged) as (code, Swedish label)."""
    from app.journal import address_roles
    return list(address_roles.register().roles)


def _vardplan_form(patient_guid, preselect):
    """#1065: the care-plan note form, on its own page so the journal page
    does not ask request.pdhc for care plans on every view. The plans are the
    patient's ACTIVE CarePlans, read with the person's bearer; a failure is
    named, never an empty list. C1: the person picks an ongoing vårdkontakt
    OR creates a new one in the same step."""
    from datetime import datetime
    from app.journal import vardplan
    actor = _actor()
    if not actor.writes:
        return _refused(patient_guid, 403, "role", "Endast läkare och sjuksköterskor vid "
                        "patientens vårdenhet skriver vårdplansnoteringar (D5).")
    try:
        encounters = service.ongoing_encounters(patient_guid, actor, include=preselect)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    except service.cdr.NotConfigured as e:
        return _refused(patient_guid, 503, "cdr_not_configured", e.message)
    ids = [e["id"] for e in encounters]
    selected = preselect if preselect in ids else (ids[0] if ids else "ny")
    plans = vardplan.active_care_plans(patient_guid)
    g.audit_detail = {"encounter": preselect, "ongoing_encounters": len(encounters),
                      "care_plans": "error" if plans.error else len(plans.plans)}
    return render_template("journal/vardplan_form.html", patient_guid=patient_guid,
                           encounters=encounters, selected=selected, plans=plans,
                           actor=actor, classes=service.ENCOUNTER_CLASS,
                           now_local=service.local_input(datetime.now(service.TZ)),
                           address_roles=_address_roles())


@bp.get("/journal/patient/<patient_guid>/vardplan")
@patient_route("journal_vardplan_form")
def vardplan_form_any(patient_guid):
    return _vardplan_form(patient_guid, _guid(request.args.get("vardkontakt") or ""))


@bp.get("/journal/patient/<patient_guid>/vardkontakt/<post_id>/vardplan")
@patient_route("journal_vardplan_form")
def vardplan_form(patient_guid, post_id):
    """The form reached from one vårdkontakt: that one preselected."""
    pid = _guid(post_id)
    if pid is None:
        return _refused(patient_guid, 404, "no_post", "Posten finns inte.")
    return _vardplan_form(patient_guid, pid)


@bp.post("/journal/patient/<patient_guid>/vardplan")
@patient_route("journal_create_vardplan", write=True)
def create_vardplan_any(patient_guid):
    """C1: the form's `vardkontakt` is an ongoing encounter's id, or `ny` —
    then the encounter is created in the same step (same rules as
    create_encounter) and the note written on it."""
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    choice = (request.form.get("vardkontakt") or "").strip().lower()
    if choice != "ny":
        pid = _guid(choice)
        if pid is None:
            return _refused(patient_guid, 400, "form", "Välj en pågående vårdkontakt eller "
                            "Ny vårdkontakt.")
        return _create_vardplan_on(patient_guid, pid)
    try:
        enc, ev = service.create_vardplan_with_encounter(patient_guid, _actor(),
                                                         g.access_blob, request.form)
    except service.EncounterCreatedNoteFailed as e:
        g.audit_detail = dict(getattr(g, "audit_detail", None) or {},
                              encounter_created=e.encounter.target_id,
                              encounter_event=e.encounter.guid, note_refused=e.cause.code)
        return _refused(patient_guid, e.status, e.code, e.message, partial=True)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    g.audit_detail = dict(getattr(g, "audit_detail", None) or {},
                          encounter_created=enc.target_id, encounter_event=enc.guid)
    _addressed(ev)
    return _done(patient_guid, ev, "Vårdkontakten och vårdplansnoteringen är registrerade "
                 "(version 1, osignerade).")


def _create_vardplan_on(patient_guid, pid):
    try:
        ev = service.create_vardplan(patient_guid, _actor(), g.access_blob, pid, request.form)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    _addressed(ev)
    return _done(patient_guid, ev, "Vårdplansnoteringen är registrerad (version 1, osignerad).")


@bp.post("/journal/patient/<patient_guid>/vardkontakt/<post_id>/vardplan")
@patient_route("journal_create_vardplan", write=True)
def create_vardplan(patient_guid, post_id):
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    pid = _guid(post_id)
    if pid is None:
        return _refused(patient_guid, 404, "no_post", "Posten finns inte.")
    return _create_vardplan_on(patient_guid, pid)


def _addressed(ev):
    """#1065: the addresses go into the write's log row (ids, never text)."""
    from app.journal.models import JournalRecipient
    roles = [r.role for r in JournalRecipient.query.filter_by(provenance_guid=ev.guid).all()]
    g.audit_detail = dict(getattr(g, "audit_detail", None) or {}, addresses=roles)


@bp.post("/journal/patient/<patient_guid>/vardkontakt/<post_id>/beslut")
@patient_route("journal_create_decision", write=True)
def create_decision(patient_guid, post_id):
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    pid = _guid(post_id)
    if pid is None:
        return _refused(patient_guid, 404, "no_post", "Posten finns inte.")
    try:
        ev = service.create_decision(patient_guid, _actor(), g.access_blob, pid, request.form)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    return _done(patient_guid, ev, "Beslutet är registrerat (version 1, osignerat).")


def _decision_form_page(patient_guid, preselect):
    """#1090 (auto-vårdkontakt): the medical-decision form on its own page, the
    mirror of _vardplan_form. The decider picks an ongoing vårdkontakt OR
    creates a new one in the same step, so a decision is never blocked by a
    missing encounter. The underlag options are built exactly as on the
    patient page (vidimerade svar + visible journal posts)."""
    from datetime import datetime
    from app.journal import decision
    actor = _actor()
    if not decision.may_decide(actor):
        return _refused(patient_guid, 403, "beslut_role", decision.MSG_WHO)
    try:
        encounters = service.ongoing_encounters(patient_guid, actor, include=preselect)
        jview = service.load(patient_guid, actor)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    except service.cdr.NotConfigured as e:
        return _refused(patient_guid, 503, "cdr_not_configured", e.message)
    from app.vidimering import service as vidimering
    try:
        vview = vidimering.for_patient(patient_guid, actor)
    except (service.JournalError, service.cdr.NotConfigured):
        vview = None
    options = service.underlag_options(patient_guid, actor, jview, vview)
    ids = [e["id"] for e in encounters]
    selected = preselect if preselect in ids else (ids[0] if ids else "ny")
    from app.journal import vardplan
    plans = vardplan.active_care_plans(patient_guid)   # #1093: bind the decision to a vårdplan
    g.audit_detail = {"encounter": preselect, "ongoing_encounters": len(encounters),
                      "care_plans": "error" if plans.error else len(plans.plans)}
    return render_template("journal/decision_form.html", patient_guid=patient_guid,
                           encounters=encounters, selected=selected, options=options,
                           plans=plans, actor=actor, classes=service.ENCOUNTER_CLASS,
                           now_local=service.local_input(datetime.now(service.TZ)))


@bp.get("/journal/patient/<patient_guid>/beslut")
@patient_route("journal_create_decision")
def decision_form_any(patient_guid):
    """The decision form on its own page (pågående eller ny vårdkontakt)."""
    return _decision_form_page(patient_guid, _guid(request.args.get("vardkontakt") or ""))


@bp.get("/journal/patient/<patient_guid>/vardkontakt/<post_id>/beslut-form")
@patient_route("journal_create_decision")
def decision_form(patient_guid, post_id):
    """The decision form reached from one vårdkontakt: that one preselected."""
    pid = _guid(post_id)
    if pid is None:
        return _refused(patient_guid, 404, "no_post", "Posten finns inte.")
    return _decision_form_page(patient_guid, pid)


@bp.post("/journal/patient/<patient_guid>/beslut")
@patient_route("journal_create_decision", write=True)
def create_decision_any(patient_guid):
    """#1090: the form's `vardkontakt` is an ongoing encounter's id, or `ny` —
    then the vårdkontakt is created in the same step and the decision made on
    it (create_decision_with_encounter)."""
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    choice = (request.form.get("vardkontakt") or "").strip().lower()
    if choice != "ny":
        pid = _guid(choice)
        if pid is None:
            return _refused(patient_guid, 400, "form", "Välj en pågående vårdkontakt eller "
                            "Ny vårdkontakt.")
        try:
            ev = service.create_decision(patient_guid, _actor(), g.access_blob, pid, request.form)
        except service.JournalError as e:
            return _refused(patient_guid, e.status, e.code, e.message)
        return _done(patient_guid, ev, "Beslutet är registrerat (version 1, osignerat).")
    try:
        enc, ev = service.create_decision_with_encounter(patient_guid, _actor(),
                                                         g.access_blob, request.form)
    except service.EncounterCreatedDecisionFailed as e:
        g.audit_detail = dict(getattr(g, "audit_detail", None) or {},
                              encounter_created=e.encounter.target_id,
                              encounter_event=e.encounter.guid, decision_refused=e.cause.code)
        return _refused(patient_guid, e.status, e.code, e.message, partial=True)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    g.audit_detail = dict(getattr(g, "audit_detail", None) or {},
                          encounter_created=enc.target_id, encounter_event=enc.guid)
    return _done(patient_guid, ev, "Vårdkontakten och beslutet är registrerade "
                 "(version 1, osignerade).")


@bp.post("/journal/patient/<patient_guid>/beslut/<post_id>/bestall")
@patient_route("journal_order_from_decision", write=True)
def order_from_decision(patient_guid, post_id):
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    pid = _guid(post_id)
    if pid is None:
        return _refused(patient_guid, 404, "no_post", "Posten finns inte.")
    try:
        sr = service.order_from_decision(patient_guid, _actor(), pid, request.form)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    g.audit_detail = dict(getattr(g, "audit_detail", None) or {}, decision=pid,
                          service_request=sr.get("guid"))
    flash(f"Beställningen är skapad som utkast i request.pdhc (id {str(sr.get('guid'))[:8]}) "
          "med beslutet som underlag. Skicka den från request.pdhc.")
    return redirect(url_for("journal.patient_page", patient_guid=patient_guid,
                            _anchor=f"post-{pid}"), code=303)


@bp.post("/journal/patient/<patient_guid>/<slug>/<post_id>/<action>")
@patient_route("journal_action", write=True)
def act(patient_guid, slug, post_id, action):
    rtype = service.SLUGS.get(slug)
    activity = service.ACTION_SLUGS.get(action)
    pid = _guid(post_id)
    g.audit_detail = {"activity": activity or action}
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    if rtype is None or activity is None or pid is None:
        return _refused(patient_guid, 404, "no_post", "Okänd post eller åtgärd.")
    try:
        ev = service.act(patient_guid, _actor(), g.access_blob, rtype, pid, activity,
                         request.form)
    except service.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    return _done(patient_guid, ev,
                 f"{ACTIVITY_SV[ev.activity]}: "
                 f"{(service.KIND_SV.get(ev.post_kind) or service.TYPE_SV[rtype]).lower()} "
                 f"version {ev.target_version}.")
