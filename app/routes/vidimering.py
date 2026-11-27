"""Vidimering routes (#1056; moved from record.pdhc, #1064).

  GET  /journal/vidimering?flik=mina|enhet            the worklist "Svar att vidimera"
  POST /journal/patient/<g>/vidimering/<task>         vidimera (CSRF, D5, second factor)
  flask sync-vidimering [--batch N] [--init-at-head | --from-start]

The worklist lists many patients, so it is not a patient route: each row is
behind eps care-access-check (app/vidimering/service), and the read is logged
in dashboard_audit as one `journal_read` row per patient shown (PDL 4:3), with
the patient guid and the task, never a value. The POST is a patient route
(gate + attempt and outcome rows, app/journal/access.patient_route(write=True)).

DORMANT until a journal_cutover row exists: the worklist answers 503 and the
sync refuses — including --init-at-head, because the cursor arrives with the
import (#1064 step 5) and a second one would collide with it.
"""
from __future__ import annotations

import uuid

import click
from flask import (Blueprint, current_app, flash, g, redirect, render_template, request,
                   url_for)

from app.journal import audit
from app.journal import service as journal
from app.journal.access import dormant_response, is_su, journal_active, patient_route, user_label
from app.services.csrf import csrf_valid
from app.vidimering import service, sync

bp = Blueprint("vidimering", __name__)


@bp.get("/journal/vidimering")
def worklist():
    if not journal_active():
        return dormant_response()
    blob = g.access_blob
    tab = request.args.get("flik") or "mina"
    wl = service.worklist(blob, tab)
    for pg in sorted({r["patient_guid"] for r in wl.rows}):
        ok = audit.write(pg, "vidimering_worklist", "served", 200,
                         "su_admin" if is_su(blob) else "same_unit",
                         {"tasks": [r["guid"] for r in wl.rows if r["patient_guid"] == pg],
                          "tab": wl.tab})
        if not ok:
            return render_template("journal/message.html", title="Svar att vidimera", text=(
                "Läsningen kunde inte loggas och listan visas därför inte. Försök igen.")), 503
    resp = current_app.make_response(render_template(
        "journal/vidimering.html", wl=wl, who=user_label(blob)))
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _guid(raw):
    try:
        return str(uuid.UUID(str(raw)))
    except (ValueError, TypeError):
        return None


@bp.post("/journal/patient/<patient_guid>/vidimering/<task_guid>")
@patient_route("vidimering", write=True)
def vidimera(patient_guid, task_guid):
    tab = request.form.get("flik") or "mina"
    tid = _guid(task_guid)
    g.audit_detail = {"task": tid or "invalid"}
    if not csrf_valid():
        return _refused(patient_guid, 400, "csrf", "Formuläret har gått ut. Ladda om sidan.")
    if tid is None:
        return _refused(patient_guid, 404, "no_task", "Uppgiften finns inte.")
    actor = journal.actor_from(g.access_blob, g.access_decision)
    try:
        ev = service.vidimera(patient_guid, actor, g.access_blob, tid)
    except journal.JournalError as e:
        return _refused(patient_guid, e.status, e.code, e.message)
    g.audit_detail = {"task": tid, "activity": "vidimerad", "target": ev.target_ref,
                      "event": ev.guid}
    flash(f"Vidimerat: {ev.target_ref}.")
    if request.form.get("tillbaka") == "patient":
        return redirect(url_for("journal.patient_page", patient_guid=patient_guid,
                                _anchor="vidimering"), code=303)
    return redirect(url_for("vidimering.worklist", flik=tab), code=303)


def _refused(patient_guid, status, code, message):
    g.audit_detail = dict(getattr(g, "audit_detail", None) or {}, refused=code)
    return render_template("journal/journal_message.html", patient_guid=patient_guid,
                           message=message, code=code, worklist=True), status


def register_cli(app) -> None:
    @app.cli.command("sync-vidimering")
    @click.option("--batch", default=1000, show_default=True,
                  help="At most this many feed events in this run.")
    @click.option("--init-at-head", is_flag=True,
                  help="First run only: start AFTER everything cdr1 holds today "
                       "(older results make no tasks).")
    @click.option("--from-start", is_flag=True,
                  help="First run only: read cdr1's whole feed (every old final result "
                       "becomes a task).")
    def sync_vidimering(batch, init_at_head, from_start):
        """Make vidimering tasks from cdr1's change feed (#1056). Idempotent."""
        if not journal_active():
            raise click.ClickException(
                "the journal is dormant in dashboard.pdhc (no journal_cutover row): it "
                "moves here with `flask journal-import --apply` (#1064 step 5), which "
                "also brings record's cursor. Nothing was read or written.")
        if init_at_head and from_start:
            raise click.ClickException("choose one of --init-at-head / --from-start")
        if init_at_head or from_start:
            try:
                c = sync.initialise("at_head" if init_at_head else "from_start")
            except ValueError as e:
                raise click.ClickException(str(e))
            click.echo(f"cursor initialised {c.initialised_as} at seq {c.seq}")
            if init_at_head:
                return
        try:
            r = sync.run(batch)
        except sync.NotInitialised:
            raise click.ClickException(
                "the cursor is not initialised: run once with --init-at-head (or --from-start)")
        click.echo(f"seq {r.cursor_from}->{r.cursor_to}: {r.seen} events, {r.created} tasks, "
                   f"{r.superseded} superseded, {r.cancelled_eie} entered-in-error, "
                   f"skipped {r.skipped}{', more waiting' if r.more else ''}")
        if r.error:
            raise click.ClickException(f"stopped: {r.error}")
