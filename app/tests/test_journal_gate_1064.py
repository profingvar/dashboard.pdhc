"""#1064: the journal's gates in dashboard.pdhc — the parts record never had.

* the FRONT DOOR: a journal path is care-delivery only, so the secondary-use
  (analysis-phase) basis that opens the patient dashboard never opens it;
* D9 layered on that: the role is read at the PATIENT's unit;
* record.pdhc's on-behalf calls: its key AND the person's bearer, GET only,
  journal-API prefixes only;
* DORMANT until a journal_cutover row exists — pages, API, writes and the
  sync CLI all refuse by name;
* the patient dashboard's "Journal" link: record.pdhc while dormant, the
  internal page once active.

Synthetic data only.
"""
from __future__ import annotations

import re

import pytest
import requests

from app.auth import _dashboard_access_allowed
from app.journal.models import JournalEvent
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    BEARER, PATIENT, RECORD_KEY, SU, UNIT_A, UNIT_B, app, as_user, audit_rows, client, csrf,
    dormant_app, dormant_client, jwho, professional, services)
from app.tests.test_journal_journal_1064 import (  # noqa: F401 - fixture
    doctor, make_note, new_encounter, nurse, world)

#: secondary use only: the analysis phase, no care unit at all
ANALYST = {"user_guid": "66666666-6666-4666-8666-666666666666", "display_name": "Analytiker",
           "user_type": "professional", "is_su_admin": False,
           "session_phases": ["analysis"], "affiliations": []}

JOURNAL_PATHS = [f"/journal/patient/{PATIENT}", "/journal/vidimering",
                 f"/api/v1/journal/patients/{PATIENT}/encounters",
                 f"/api/v1/patient-extract/{PATIENT}"]


# ================================================================ the front door

@pytest.mark.parametrize("path", JOURNAL_PATHS)
def test_secondary_use_never_opens_the_journal(path):
    # the control: the same blob DOES open the patient dashboard
    assert _dashboard_access_allowed(f"/dashboard/patients/{PATIENT}", ANALYST) is True
    assert _dashboard_access_allowed(path, ANALYST) is False


@pytest.mark.parametrize("path", JOURNAL_PATHS)
def test_secondary_use_is_refused_through_the_real_loader(client, as_user, world, path):
    as_user(ANALYST)
    assert client.get(path).status_code == 403
    assert audit_rows() == []                  # stopped at the door, before the gate


def test_a_care_relationship_knocks(client, as_user, world):
    as_user(doctor())
    assert client.get(f"/journal/patient/{PATIENT}").status_code == 200


# ================================================================ D9 at the patient's unit

def test_a_doctor_elsewhere_with_another_role_at_the_patients_unit_is_refused(
        client, as_user, world):
    """Doctor at A, `other_care` at B; the patient is listed at B only."""
    blob = doctor()
    blob["affiliations"].append({"care_unit_guid": UNIT_B, "care_unit_name": "Enhet B",
                                 "role": "other_care"})
    as_user(blob)
    world.services.patient_units = [UNIT_B]
    r = client.get(f"/journal/patient/{PATIENT}")
    assert r.status_code == 403
    (row,) = audit_rows(action="open_journal")
    assert row.outcome == "denied" and row.event_type == "journal_refused"


def test_the_same_doctor_at_the_patients_unit_is_allowed(client, as_user, world):
    as_user(doctor())
    world.services.patient_units = [UNIT_A]
    assert client.get(f"/journal/patient/{PATIENT}").status_code == 200
    (row,) = audit_rows(action="open_journal")
    assert row.outcome == "served" and row.event_type == "journal_read"


def test_eps_unreachable_is_undetermined_not_denied(client, as_user, world):
    as_user(doctor())
    world.services.eps_clinics_status = 502
    assert client.get(f"/journal/patient/{PATIENT}").status_code == 503


# ================================================================ record.pdhc on behalf

def _ob(client, path, *, key=RECORD_KEY, bearer=BEARER, method="get"):
    h = {"X-Source-Service": "record.pdhc"}
    if key is not None:
        h["X-Service-Key"] = key
    if bearer is not None:
        h["Authorization"] = f"Bearer {bearer}"
    c = client.application.test_client()            # no session: only the headers count
    return getattr(c, method)(path, headers=h)


def test_record_reads_the_journal_api_on_behalf_of_the_person(client, as_user, world):
    make_note(client, as_user)
    r = _ob(client, f"/api/v1/journal/patients/{PATIENT}/encounters")
    assert r.status_code == 200, r.get_data(as_text=True)
    (enc,) = r.get_json()["encounters"]
    assert enc["notes"] == 1
    row = audit_rows(action="api_journal_encounters")[-1]
    assert row.payload["on_behalf_service"] == "record.pdhc"
    assert row.user_guid == doctor()["user_guid"]        # logged as the PERSON


@pytest.mark.parametrize("label,kw", [
    ("no key", {"key": None}),
    ("wrong key", {"key": "not-the-key"}),
    ("no bearer", {"bearer": None}),
])
def test_record_without_key_and_bearer_is_refused(client, as_user, world, label, kw):
    as_user(doctor())
    assert _ob(client, f"/api/v1/journal/patients/{PATIENT}/encounters", **kw).status_code == 403


@pytest.mark.parametrize("path", [f"/journal/patient/{PATIENT}/vardkontakt",
                                  f"/api/v1/journal/patients/{PATIENT}/encounters"])
def test_record_may_not_post_on_behalf(client, as_user, world, path):
    """403 at the loader — even under a listed prefix (there a 405 would mean
    the method check was skipped and the request got as far as routing)."""
    as_user(doctor())
    r = _ob(client, path, method="post")
    assert r.status_code == 403
    assert JournalEvent.query.count() == 0


@pytest.mark.parametrize("path", [f"/journal/patient/{PATIENT}", "/journal/vidimering",
                                  f"/dashboard/patients/{PATIENT}"])
def test_record_may_not_reach_a_page_outside_its_prefixes(client, as_user, world, path):
    as_user(doctor())
    assert _ob(client, path).status_code == 403


def test_an_unset_record_key_admits_nobody(client, as_user, world, app):
    as_user(doctor())
    app.config["RECORD_DASHBOARD_KEY"] = ""
    assert _ob(client, f"/api/v1/journal/patients/{PATIENT}/encounters",
               key="").status_code == 403


def test_the_export_api_refuses_an_unknown_encounter(client, as_user, world):
    as_user(doctor())
    r = _ob(client, f"/api/v1/journal/patients/{PATIENT}/encounters/"
                    f"00000000-0000-4000-8000-000000000000/export")
    assert r.status_code == 404


def test_the_export_api_returns_the_encounter_and_its_notes(client, as_user, world):
    enc, note = make_note(client, as_user)
    r = _ob(client, f"/api/v1/journal/patients/{PATIENT}/encounters/{enc}/export")
    assert r.status_code == 200, r.get_data(as_text=True)
    b = r.get_json()
    assert b["encounter"]["resourceType"] == "Encounter" and b["encounter"]["id"] == enc
    assert [n["resource"]["id"] for n in b["notes"]] == [note]
    assert b["decisions"] == [] and b["hidden"] == 0 and b["emergency"] is False


def test_the_export_api_hides_a_post_under_sparr(client, as_user, world):
    enc, note = make_note(client, as_user)
    world.eps.answer = {"allowed": False, "zone": 3, "access_basis": None,
                        "reason": "sparr"}
    r = _ob(client, f"/api/v1/journal/patients/{PATIENT}/encounters/{enc}/export")
    assert r.status_code == 403


# ================================================================ dormant

@pytest.mark.parametrize("path", JOURNAL_PATHS + [
    f"/api/v1/journal/patients/{PATIENT}/provenance",
    f"/api/v1/journal/patients/{PATIENT}/tasks"])
def test_dormant_until_the_cutover_row_exists(dormant_client, as_user, services, path):
    as_user(doctor())
    r = dormant_client.get(path)
    assert r.status_code == 503, (path, r.status_code)
    assert "journal_dormant" in r.get_data(as_text=True) or \
        "inte i drift" in r.get_data(as_text=True)


def test_dormant_refuses_a_write_before_any_call(dormant_client, as_user, services,
                                                 monkeypatch):
    as_user(doctor())
    monkeypatch.setattr(requests, "post", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("no call while dormant")))
    r = new_encounter(dormant_client)
    assert r.status_code == 503
    assert JournalEvent.query.count() == 0


def test_dormant_sync_refuses(dormant_app):
    r = dormant_app.test_cli_runner().invoke(args=["sync-vidimering", "--init-at-head"])
    assert r.exit_code != 0 and "journal_cutover" in r.output
    from app.journal.models import VidimeringCursor
    assert VidimeringCursor.query.count() == 0


# ================================================================ the link from the dashboard

def test_record_link_points_at_record_while_dormant_and_here_once_active(
        dormant_app, as_user):
    from app.journal.access import journal_active
    from app.routes.loggkontroll import record_link
    from app.tests.journal_harness import cut_over
    blob = doctor()
    with dormant_app.test_request_context():
        assert journal_active() is False
        assert record_link(blob, PATIENT) == f"https://record.test/patient/{PATIENT}"
    cut_over(dormant_app)
    with dormant_app.test_request_context():
        assert record_link(blob, PATIENT) == f"/journal/patient/{PATIENT}"
        # a viewer without doctor/nurse anywhere still gets no link
        assert record_link(professional("other_care"), PATIENT) == ""


def test_the_journal_page_has_no_personnummer_shape(client, as_user, world):
    make_note(client, as_user)
    html = client.get(f"/journal/patient/{PATIENT}").get_data(as_text=True)
    assert not re.search(r"\b(19|20)\d{6}[-+]?\d{4}\b", html)


def test_the_patient_dashboard_link_opens_the_page_not_the_api(client, as_user, world):
    # Found in production 2026-11-30: the link pointed at the JSON API.
    import re
    as_user(doctor())
    html = client.get(f"/journal/patient/{PATIENT}").get_data(as_text=True)
    hrefs = re.findall(r'href="([^"]+)"', html)
    assert f"/dashboard/view/{PATIENT}" in hrefs
    assert not [h for h in hrefs if h.startswith("/dashboard/patients/")]
