"""#1066: the menu's SECOND row, for the open patient (operator 2026-12-02).

Menu rules: the top row holds only global choices; a second row holds the
compact choices for the OPEN patient — Patientens dashboard, Journal,
Dokument och utlämnanden, Beställ vård (#1068), Bjud in till patientappen. It appears only on a page whose URL names a
patient (a guid view argument on one of the patient blueprints below).

Every link carries the patient's platform GUID and nothing else — never a
personnummer: the guid comes from the URL, canonicalised by uuid.UUID, so a
value that is not a GUID gives no row at all.

The row is links only. Each target applies its own access check; showing a
link reveals nothing that the guid in the URL did not already say. Journal
and Dokument are shown on the same basis as the buttons on the patient page
(loggkontroll.record_link / record_base: SU, or doctor/nurse somewhere).
"""
from __future__ import annotations

import uuid
from typing import Optional

from flask import g, request, url_for

#: Blueprints whose pages, with a patient guid in the URL, are the open
#: patient's pages. JSON routes render no template, so they never get here.
PATIENT_BLUEPRINTS = frozenset({"dashboard", "charts", "documents", "journal",
                                "vidimering", "loggkontroll", "invite"})
GUID_ARGS = ("guid", "patient_guid")

#: which item is the current one, by endpoint / blueprint
_ACTIVE = {"dashboard.patient_view": "dashboard", "charts.charts_page": "dashboard",
           "documents.page": "documents", "loggkontroll.page": "documents"}
_ACTIVE_BLUEPRINT = {"invite": "invite", "vidimering": "vidimering"}


def canonical(raw) -> Optional[str]:
    try:
        return str(uuid.UUID(str(raw)))
    except (ValueError, TypeError, AttributeError):
        return None


def open_patient_guid() -> Optional[str]:
    """The open patient's guid on a patient page, else None."""
    if request.blueprint not in PATIENT_BLUEPRINTS or request.path.startswith("/api/"):
        return None
    args = request.view_args or {}
    for key in GUID_ARGS:
        if args.get(key):
            return canonical(args[key])
    return None


def build(blob, guid: str) -> list[dict]:
    """The second row's items for this viewer and patient."""
    from app.routes.loggkontroll import record_base, record_link
    active = _ACTIVE.get(request.endpoint or "") or _ACTIVE_BLUEPRINT.get(request.blueprint or "") or (
        ("vardplan" if (request.endpoint or "").endswith("vardplan") else "journal")
        if request.blueprint == "journal" else "")
    items = [{"key": "dashboard", "label": "Patientens dashboard", "id": "patient-dashboard-nav",
              "href": url_for("dashboard.patient_view", guid=guid)}]
    journal = record_link(blob, guid)
    if journal.startswith("/journal/"):
        items.append({"key": "journal", "label": "Journal", "id": "journal-nav", "href": journal})
        # operator 2026-12-02: moved here from buttons on the patient dashboard
        items.append({"key": "vardplan", "label": "Ny vårdplansnotering", "id": "vardplan-nav",
                      "href": journal + "/vardplan"})
        items.append({"key": "vidimering", "label": "Svar att vidimera", "id": "vidimering-nav",
                      "href": url_for("vidimering.worklist")})
    if record_base(blob):
        items.append({"key": "documents", "label": "Dokument och utlämnanden",
                      "id": "documents-nav", "href": url_for("documents.page", guid=guid)})
    # #1068: "Beställ vård" opens request.pdhc with ONLY this patient
    # (operator 2026-12-02). Same basis as Dokument; request re-checks the
    # patient itself. Unset REQUEST_BASE_URL -> no button, never a guess.
    from app.services.order_care_link import order_care_url
    order = order_care_url(guid) if record_base(blob) else None
    if order:
        items.append({"key": "order", "label": "Beställ vård", "id": "order-care-nav",
                      "href": order})
    # Operator 2026-12-02: the invite to the patient app sits in this row,
    # next to Beställ vård (it was a button on the charts/dashboard pages).
    from app.auth import has_invite_page_access
    if has_invite_page_access(blob):
        items.append({"key": "invite", "label": "Bjud in till patientappen",
                      "id": "invite-nav", "href": url_for("invite.form", guid=guid)})
    for it in items:
        it["active"] = it["key"] == active
    return items


def context() -> dict:
    """Template context: `patient_nav` = the second row, or None."""
    try:
        guid = open_patient_guid()
    except RuntimeError:  # no request context
        return {"patient_nav": None}
    if not guid:
        return {"patient_nav": None}
    return {"patient_nav": build(getattr(g, "access_blob", None), guid)}
