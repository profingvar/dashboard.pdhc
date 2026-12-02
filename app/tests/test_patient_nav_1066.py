"""#1066: one entry — the menu's two rows and "Dokument och utlämnanden".

Operator 2026-12-02: the doctor chooses the patient once, here. The top row
starts with "PDHC / services" and holds only global choices; a second row,
only while a patient is open, holds Patientens dashboard, Journal and
Dokument och utlämnanden. The documents tab links to record.pdhc's existing
pages for the same patient guid (nothing moves). Links carry the guid, never
a personnummer; no menu mentions simulated or synthetic data.

Through the real routes with AUTH_MODE=sso (journal harness: journal live,
RECORD_URL=https://record.test). Synthetic data only.
"""
from __future__ import annotations

import re

import pytest
from flask import render_template

from app.tests.journal_harness import (  # noqa: F401 - fixtures
    PATIENT, SU, app, as_user, client, csrf, dormant_app, jwho, professional, services)
from app.tests.test_journal_journal_1064 import (  # noqa: F401 - fixture
    doctor, make_note, new_encounter, nurse, world)

REC = "https://record.test"
SERVICES_URL = "https://www.pdhc.se/services.html"
PNR = re.compile(r"\b(19|20)?\d{6}[-+]?\d{4}\b")


def _nav(html: str, nav_id: str) -> str | None:
    m = re.search(rf'<nav [^>]*id="{nav_id}"[^>]*>(.*?)</nav>', html, re.S)
    return m.group(1) if m else None


def _links(fragment: str) -> list[tuple[str, str]]:
    """(href, visible text) of every <a> in a fragment."""
    return [(h, re.sub(r"<[^>]+>", "", t).strip())
            for h, t in re.findall(r'<a [^>]*?href="([^"]+)"[^>]*>(.*?)</a>', fragment, re.S)]


def _get(client, path):
    r = client.get(path)
    assert r.status_code == 200, (path, r.status_code, r.get_data(as_text=True)[:300])
    return r.get_data(as_text=True)


PATIENT_PAGES = [f"/dashboard/view/{PATIENT}", f"/patient/{PATIENT}/dokument"]


# ================================================================ the top row

@pytest.mark.parametrize("path", PATIENT_PAGES)
def test_the_top_row_starts_with_pdhc_services(client, as_user, path):
    as_user(doctor())
    top = _nav(_get(client, path), "nav-top")
    assert top is not None
    assert _links(top)[0] == (SERVICES_URL, "PDHC / services")


def test_the_top_row_holds_no_patient_choice(client, as_user, world):
    as_user(doctor())
    top = _nav(_get(client, f"/journal/patient/{PATIENT}"), "nav-top")
    assert PATIENT not in top
    assert 'id="journal-nav"' not in top and "Dokument" not in top


# ================================================================ the second row

@pytest.mark.parametrize("path", PATIENT_PAGES)
def test_the_second_row_appears_on_the_open_patients_pages(client, as_user, path):
    as_user(doctor())
    sub = _nav(_get(client, path), "nav-patient")
    assert sub is not None, path
    assert _links(sub) == [
        (f"/dashboard/view/{PATIENT}", "Patientens dashboard"),
        (f"/journal/patient/{PATIENT}", "Journal"),
        (f"/journal/patient/{PATIENT}/vardplan", "Ny vårdplansnotering"),
        ("/journal/vidimering", "Svar att vidimera"),
        (f"/patient/{PATIENT}/dokument", "Dokument och utlämnanden"),
        (f"https://request.test/service-requests/create?patient={PATIENT}", "Beställ vård"),
        (f"/bjud-in-patient/{PATIENT}", "Bjud in till patientappen")]


def test_the_second_row_is_on_the_journal_page_with_journal_current(client, as_user, world):
    as_user(doctor())
    sub = _nav(_get(client, f"/journal/patient/{PATIENT}"), "nav-patient")
    assert f'href="/journal/patient/{PATIENT}" id="journal-nav" class="active"' in sub


def test_no_second_row_without_an_open_patient(app, as_user):
    """A page with no patient in its URL (the picker, the inbox) gets no
    second row; the same template on a patient URL does."""
    from flask import g
    for path in ("/select", "/journal/inkorg", "/journal/vidimering", "/admin/audit"):
        with app.test_request_context(path):
            g.access_blob = doctor()
            html = render_template("base.html")
        assert _nav(html, "nav-patient") is None, path
        assert _nav(html, "nav-top") is not None
    with app.test_request_context(f"/dashboard/view/{PATIENT}"):
        g.access_blob = doctor()
        assert _nav(render_template("base.html"), "nav-patient") is not None


def test_no_second_row_for_a_json_route_or_a_guid_that_is_not_one(app):
    from app.patient_nav import open_patient_guid
    with app.test_request_context(f"/dashboard/patients/{PATIENT}"):
        assert open_patient_guid() == PATIENT          # a page of the dashboard blueprint
    with app.test_request_context(f"/api/v1/journal/patients/{PATIENT}/encounters"):
        assert open_patient_guid() is None
    with app.test_request_context("/dashboard/view/191212121212"):
        assert open_patient_guid() is None             # not a guid: no row, nothing echoed


def test_a_viewer_without_doctor_or_nurse_gets_only_the_dashboard_item(client, as_user):
    as_user(professional("other_care"))
    sub = _nav(_get(client, f"/dashboard/view/{PATIENT}"), "nav-patient")
    # any professional reaches the invite page, which says why they cannot invite (#1050)
    assert [t for _, t in _links(sub)] == ["Patientens dashboard", "Bjud in till patientappen"]


def test_journal_item_is_absent_while_the_journal_is_dormant(dormant_app):
    from flask import g
    with dormant_app.test_request_context(f"/dashboard/view/{PATIENT}"):
        g.access_blob = doctor()
        sub = _nav(render_template("base.html"), "nav-patient")
    assert [t for _, t in _links(sub)] == ["Patientens dashboard", "Dokument och utlämnanden", "Beställ vård",
                                         "Bjud in till patientappen"]


# ================================================================ guid, never a personnummer

def test_every_menu_link_carries_the_guid_never_a_personnummer(client, as_user, world):
    make_note(client, as_user)
    for path in PATIENT_PAGES + [f"/journal/patient/{PATIENT}"]:
        html = _get(client, path)
        sub, top = _nav(html, "nav-patient"), _nav(html, "nav-top")
        for href, text in _links(sub):
            if text == "Svar att vidimera":     # the worklist, not one patient's page
                assert href == "/journal/vidimering", href
                continue
            assert PATIENT in href, href
        assert not PNR.search(sub) and not PNR.search(top), path


def test_the_documents_links_carry_the_guid_only(client, as_user):
    as_user(doctor())
    html = _get(client, f"/patient/{PATIENT}/dokument")
    body = html.split('id="documents"', 1)[1]
    hrefs = [h for h, _ in _links(body)]
    assert hrefs[:6] == [f"{REC}/patient/{PATIENT}{p}" for p in
                         ("", "/labbsvar", "/patientoversikt", "/utskrivningsrapport",
                          "/utdrag", "/utlamnanden")]
    assert not PNR.search(body)


# ================================================================ no simulation in menus

@pytest.mark.parametrize("path", PATIENT_PAGES)
def test_no_simulation_or_synthetic_wording_in_the_menus(client, as_user, path):
    as_user(doctor())
    html = _get(client, path)
    navs = (_nav(html, "nav-top") or "") + (_nav(html, "nav-patient") or "")
    assert navs
    assert not re.search(r"simul|syntet|synthet", navs, re.I)


def test_the_journal_label_does_not_say_synthetic(client, as_user, world):
    as_user(doctor())
    html = _get(client, f"/journal/patient/{PATIENT}")
    pilot = re.search(r'<p class="pilot">(.*?)</p>', html, re.S).group(1)
    assert not re.search(r"simul|syntet", pilot, re.I)


# ================================================================ the documents tab

def test_the_documents_tab_lists_records_pages_and_the_loggkontroll(client, as_user):
    as_user(SU)
    html = _get(client, f"/patient/{PATIENT}/dokument")
    for anchor in ("doc-record", "doc-labbsvar", "doc-patientoversikt",
                   "doc-utskrivningsrapport", "doc-utdrag", "doc-utlamnanden"):
        assert f'id="{anchor}"' in html
    assert f'id="doc-loggkontroll" href="/loggkontroll/{PATIENT}"' in html
    # opening the tab opens the patient, so the loggkontroll link works
    assert client.get(f"/loggkontroll/{PATIENT}").status_code != 403


def test_the_documents_tab_refuses_by_name_without_doctor_or_nurse(client, as_user):
    as_user(professional("other_care"))
    html = _get(client, f"/patient/{PATIENT}/dokument")
    assert 'id="documents-refused"' in html and REC not in html


def test_the_documents_tab_names_a_blank_record_url(client, as_user, app):
    app.config["RECORD_URL"] = ""
    as_user(doctor())
    html = _get(client, f"/patient/{PATIENT}/dokument")
    assert 'id="documents-unavailable"' in html and "RECORD_URL" in html


def test_the_documents_tab_refuses_a_guid_that_is_not_one(client, as_user):
    as_user(doctor())
    assert client.get("/patient/not-a-guid/dokument").status_code == 404
    assert client.get(f"/patient/urn:uuid:{PATIENT}/dokument").status_code == 404


def test_the_journal_page_opens_the_tab_and_keeps_the_discharge_button(client, as_user, world):
    enc, _ = make_note(client, as_user)
    html = _get(client, f"/journal/patient/{PATIENT}")
    assert f'href="/patient/{PATIENT}/dokument" id="journal-documents">Dokument och utlämnanden</a>' in html
    assert "Utdrag och utlämnanden i record.pdhc" not in html
    assert f'href="{REC}/patient/{PATIENT}/utskrivningsrapport/{enc}"' in html
    assert "Utskrivningsrapport (EEHRxF)" in html


def test_the_patient_dashboard_has_no_duplicated_journal_button(client, as_user):
    """Operator 2026-12-02: Journal, Ny vårdplansnotering and Svar att
    vidimera are on the second row only, not as buttons on the page."""
    as_user(doctor())
    html = _get(client, f"/dashboard/view/{PATIENT}")
    assert html.count(f'href="/journal/patient/{PATIENT}"') == 1
    assert html.count(">Ny vårdplansnotering</a>") == 1
    assert html.count(">Svar att vidimera</a>") == 1
    for gone in ('id="record-action"', 'id="vardplan-action"', 'id="record-worklist"'):
        assert gone not in html
