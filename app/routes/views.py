"""Legacy entry-point redirects (#471 item 1).

The ObservationCache-backed clinical surface is retired (operator #469 Q6 =
live CDR1 reads only, no read-through cache). The clinical UI is now the
CDR1-backed picker + charts:

  - landing ``/``          -> ``/select``              (picker, routes/picker.py)
  - ``/patient/<guid>``    -> ``/patient/<guid>/charts`` (routes/charts.py)

What was removed from here: the ObservationCache landing + patient views, the
gateway auto-refresh, the ``/refresh`` route, and the #212 SU-admin off-org
justification flow. The #212 logic is preserved in git history; its
care-delivery replacement is tracked as #471 item 2 (needs legal, #437). Note
that the deployed clinical path (``/charts``) already did not carry #212, so
this change removes no control that was live.

The ``ObservationCache`` / ``RefreshLog`` models and their prod tables were
subsequently dropped (migration ``drop0719cache01``; data backed up first).
"""
from __future__ import annotations

from flask import Blueprint, redirect, url_for

bp = Blueprint("views", __name__)


@bp.get("/")
def landing():
    """Home → the patient list (#1067, operator 2026-12-02: the default for
    everyone, läkare and sjuksköterska included); the journal's inbox only
    for a person who chose it as start page (#1065 C7), once the journal is
    live here."""
    from flask import g
    from app.journal.access import journal_active
    from app.journal.inbox import wants_inbox_start
    if wants_inbox_start(getattr(g, "access_blob", None)) and journal_active():
        return redirect(url_for("inbox.inbox_page"))
    return redirect(url_for("picker.select"))


@bp.get("/patient/<guid>")
def patient(guid):
    """Legacy per-patient URL → the CDR1 charts view."""
    return redirect(url_for("charts.charts_page", guid=guid))
