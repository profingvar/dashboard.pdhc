"""#1066: "Dokument och utlämnanden" for the open patient (operator 2026-12-02).

Step 1 of "dashboard as the single entry": the doctor chooses the patient
once, here, and reaches every record.pdhc page for that patient from this
tab — labbsvar, patientöversikt, utskrivningsrapporter (EEHRxF), the PDF
extract, the disclosures — plus dashboard's own loggkontroll. Nothing moves:
record keeps its database, its disclosure ledger and its APIs (step 4, moving
record's code here, waits).

GET /patient/<guid>/dokument is a SHELL of links, like the patient dashboard
page (routes/dashboard.patient_view): it reads no patient data, so it audits
no read. record.pdhc applies its own patient check (D9) on every target.
Every link carries the platform guid only, never a personnummer.
"""
from __future__ import annotations

from flask import Blueprint, abort, current_app, g, render_template

from app.patient_nav import canonical

bp = Blueprint("documents", __name__)

#: (anchor id, label, record path under /patient/<guid>, what it is)
RECORD_PAGES = (
    ("doc-record", "Översikt i record.pdhc", "",
     "Patientkortet, de senaste utlämnandena och alla vägar nedan på en sida."),
    ("doc-labbsvar", "Labbsvar (EEHRxF)", "/labbsvar",
     "En labbrapport per beställning i det europeiska formatet, med vidimering."),
    ("doc-patientoversikt", "Patientöversikt (EEHRxF)", "/patientoversikt",
     "HL7 Europe Patient Summary, byggd på patientregistrets översikt i eps."),
    ("doc-utskrivningsrapport", "Utskrivningsrapporter (EEHRxF)", "/utskrivningsrapport",
     "HL7 Europe Hospital Discharge Report, en per vårdkontakt i journalen."),
    ("doc-utdrag", "Utdrag (PDF)", "/utdrag",
     "Allt plattformens tjänster har om patienten, granskat före utskrift."),
    ("doc-utlamnanden", "Utlämnanden", "/utlamnanden",
     "Varje registrerat utlämnande av patientens uppgifter, från alla tjänster."),
)


@bp.get("/patient/<guid>/dokument")
def page(guid: str):
    canon = canonical(guid)
    if canon is None or canon != guid.lower():
        abort(404)
    from app.routes.invite import remember_opened_patient
    from app.routes.loggkontroll import record_base, shows_link
    remember_opened_patient(canon)
    blob = getattr(g, "access_blob", None)
    base = record_base(blob)
    links = [{"id": i, "label": label, "text": text,
              "href": f"{base}/patient/{canon}{path}"} for i, label, path, text in RECORD_PAGES] \
        if base else []
    return render_template(
        "documents.html", patient_guid=canon, links=links,
        record_configured=bool(str(current_app.config.get("RECORD_URL") or "").strip()),
        can_review_log=shows_link(blob))
