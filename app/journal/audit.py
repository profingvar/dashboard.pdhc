"""The journal's PDL log, in dashboard_audit (#1064; record's record_read_audit).

One append-only row per patient touched (B6 puts a trigger on the table).
Written in its OWN commit so a failing route cannot roll the row back with it.
`write` returns False when the row could not be stored; the gate
(app/journal/access.patient_route) then refuses a read (fail closed) and
refuses to start a write.

event_type:
  journal_read      a served read
  journal_attempt   written BEFORE a write runs
  journal_write     the outcome of a successful write
  journal_refused   any refusal (gate or action), read or write

payload_snapshot carries action, outcome, basis and the route's counts plus
dashboard's X1 tuple (purpose care, access_basis). Never a personnummer and
never journal text: the routes put only guids, refs and counts in `detail`.
"""
from __future__ import annotations

from flask import current_app, g, request, session

from app.journal.access import scope_unit_guids
from app.models import DashboardAudit, db


def event_type(outcome: str, write: bool) -> str:
    if outcome == "attempt":
        return "journal_attempt"
    if outcome == "served":
        return "journal_write" if write else "journal_read"
    return "journal_refused"


def write(patient_guid: str | None, action: str, outcome: str, status: int,
          basis: str | None, detail: dict | None = None, *, write: bool = False) -> bool:
    from app.services.audit import x1_tuple
    blob = getattr(g, "access_blob", None) or {}
    try:
        sid = blob.get("session_id") or session.get("sso_session_id")
    except RuntimeError:
        sid = blob.get("session_id")
    rule = request.url_rule.rule if request.url_rule else request.path
    route = f"{request.method} {rule}"[:256]
    payload = {**x1_tuple(blob, route), "action": action, "outcome": outcome,
               "basis": basis, "detail": detail or {}}
    if getattr(g, "source_service", None):
        payload["on_behalf_service"] = g.source_service
    row = DashboardAudit(
        user_guid=blob.get("user_guid"), user_org_guids=scope_unit_guids(blob),
        route=route, patient_guid=patient_guid, n_rows_returned=None,
        response_status=int(status), session_id=sid,
        event_type=event_type(outcome, write), payload_snapshot=payload)
    try:
        db.session.add(row)
        db.session.commit()
        return True
    except Exception:  # noqa: BLE001 - loud, never silent
        db.session.rollback()
        current_app.logger.error("journal dashboard_audit write FAILED for action=%s", action)
        return False
