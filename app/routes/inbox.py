"""The inbox (#1065 step 9; app/journal/inbox.py has the rules).

  GET  /journal/inkorg                    the list: header data only (C6)
  GET  /journal/inkorg/antal              {"count": unread} for the header
  GET  /journal/inkorg/<recipient>/oppna  mark read, then open the post on
                                          the journal page (D9, spärr, PDL log)
  POST /journal/inkorg/<recipient>/las       mark read      (CSRF)
  POST /journal/inkorg/<recipient>/kvittera  acknowledge    (CSRF)
  POST /journal/inkorg/startsida          C7: the inbox as my start page,
                                          on/off, for a care role other than
                                          läkare/sjuksköterska (CSRF, logged)

Under /journal/, so the front door is the journal's: care delivery only
(app/auth._is_journal_path); record.pdhc's on-behalf key reaches none of it.
DORMANT until a journal_cutover row exists, like the rest of the journal.

THE LOG (plan §8.2): a listing writes ONE dashboard_audit row without a
patient, with the counts and the recipient ids shown (the counter too, so
every eps check made in the person's name is accounted for); a mark writes
the inbox_event row and a dashboard_audit row for that patient.
"""
from __future__ import annotations

import uuid

from flask import (Blueprint, current_app, flash, g, jsonify, redirect, render_template,
                   request, url_for)

from app.journal import audit, inbox
from app.journal.access import dormant_response, is_su, journal_active, user_label
from app.services.csrf import csrf_valid

bp = Blueprint("inbox", __name__)

MSG_AUDIT = "Läsningen kunde inte loggas och inkorgen visas därför inte. Försök igen."


def _guid(raw):
    try:
        return str(uuid.UUID(str(raw)))
    except (ValueError, TypeError):
        return None


def _basis(blob) -> str:
    return "su_admin" if is_su(blob) else "address"


def _list_audit(blob, box, action: str) -> bool:
    return audit.write(None, action, "served", 200, _basis(blob), {
        "shown": len(box.rows), "unread": box.unread,
        "hidden": sum(box.hidden.values()), "recipients": [r["guid"] for r in box.rows]})


@bp.get("/journal/inkorg")
def inbox_page():
    if not journal_active():
        return dormant_response()
    blob = g.access_blob
    box = inbox.load(blob)
    if not _list_audit(blob, box, "inbox_list"):
        return render_template("journal/message.html", title="Inkorg", text=MSG_AUDIT), 503
    start = {"fixed": inbox.inbox_start_fixed(blob), "may_choose": inbox.may_choose_start(blob),
             "chosen": inbox.chosen_start(blob)}
    resp = current_app.make_response(render_template(
        "journal/inbox.html", box=box, who=user_label(blob), su=is_su(blob), start=start))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.get("/journal/inkorg/antal")
def inbox_count():
    if not journal_active():
        return dormant_response()
    blob = g.access_blob
    if not inbox.my_addresses(blob):
        return jsonify({"count": 0, "addresses": 0})
    box = inbox.load(blob, with_names=False)
    if not _list_audit(blob, box, "inbox_count"):
        return jsonify({"error": "audit_failed", "message": MSG_AUDIT}), 503
    resp = jsonify({"count": box.unread, "hidden": sum(box.hidden.values())})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _mark(recipient, event: str, opening: bool = False):
    blob = g.access_blob
    rid = _guid(recipient)
    if rid is None:
        return None, inbox.InboxError(404, "no_address", "Posten är inte adresserad till dig.")
    try:
        r, new = inbox.mark(blob, rid, event, session_id=(blob or {}).get("session_id"),
                            opening=opening)
    except inbox.InboxError as e:
        audit.write(None, f"inbox_{event}", "denied", e.status, _basis(blob),
                    {"recipient": rid, "refused": e.code})
        return None, e
    audit.write(r.patient_guid, f"inbox_{event}", "served", 200, _basis(blob),
                {"recipient": r.guid, "post": r.post_ref, "new": new}, write=True)
    return r, None


@bp.get("/journal/inkorg/<recipient>/oppna")
def open_post(recipient):
    if not journal_active():
        return dormant_response()
    r, err = _mark(recipient, "read", opening=True)
    if err is not None:
        return render_template("journal/message.html", title="Inkorg",
                               text=err.message), err.status
    return redirect(url_for("journal.patient_page", patient_guid=r.patient_guid,
                            _anchor=f"post-{r.post_id}"), code=303)


@bp.post("/journal/inkorg/<recipient>/<any(las, kvittera):what>")
def mark(recipient, what):
    if not journal_active():
        return dormant_response()
    if not csrf_valid():
        return render_template("journal/message.html", title="Inkorg",
                               text="Formuläret har gått ut. Ladda om sidan."), 400
    event = "read" if what == "las" else "acknowledged"
    r, err = _mark(recipient, event)
    if err is not None:
        return render_template("journal/message.html", title="Inkorg",
                               text=err.message), err.status
    flash("Markerad som läst." if event == "read" else "Kvitterad.")
    return redirect(url_for("inbox.inbox_page", _anchor=f"r-{r.guid}"), code=303)


@bp.post("/journal/inkorg/startsida")
def start_page():
    """C7: a care role other than läkare/sjuksköterska makes the inbox their
    start page, or stops. Logged like a write: an attempt row BEFORE the
    change (nothing is changed if it cannot be stored), the outcome after."""
    if not journal_active():
        return dormant_response()
    if not csrf_valid():
        return render_template("journal/message.html", title="Inkorg",
                               text="Formuläret har gått ut. Ladda om sidan."), 400
    blob = g.access_blob
    on = request.form.get("inbox_start") == "1"
    if not audit.write(None, "inbox_start_page", "attempt", 0, _basis(blob),
                       {"inbox_start": on}, write=True):
        return render_template("journal/message.html", title="Inkorg", text=(
            "Ändringen kunde inte loggas och gjordes därför inte. Försök igen.")), 503
    try:
        before = inbox.set_inbox_start(blob, on)
    except inbox.InboxError as e:
        audit.write(None, "inbox_start_page", "denied", e.status, _basis(blob),
                    {"inbox_start": on, "refused": e.code}, write=True)
        return render_template("journal/message.html", title="Inkorg",
                               text=e.message), e.status
    audit.write(None, "inbox_start_page", "served", 200, _basis(blob),
                {"inbox_start": on, "before": before}, write=True)
    flash("Inkorgen är nu din startsida." if on else "Inkorgen är inte längre din startsida.")
    return redirect(url_for("inbox.inbox_page"), code=303)
