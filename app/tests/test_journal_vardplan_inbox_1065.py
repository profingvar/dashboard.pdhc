"""#1065: vårdplansnotering (step 8), functional addresses and the inbox (step 9).

Through the real routes, with the journal tests' fakes at the HTTP boundary
(cdr1's record door and FHIR read, eps care-access-check) plus request.pdhc's
CarePlan list and eps's unit rosters. Synthetic data only; no personnummer.
"""
from __future__ import annotations

import os
import re
import uuid

import pytest
import requests
from sqlalchemy import text

from app.journal.append_only import AppendOnlyViolation
from app.journal.models import InboxEvent, JournalEvent, JournalRecipient, db
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    PATIENT, SU, UNIT_A, UNIT_B, FakeResponse, app, as_user, audit_rows, client, csrf,
    dormant_app, dormant_client, jwho, professional, services)
from app.tests.test_journal_journal_1064 import (  # noqa: F401 - fixtures
    ORG_A, act, doctor, doctor2, last_target, new_encounter, new_note, nurse, page, world)

CAREPLAN = "c4e9a1a0-1065-4000-8000-000000000001"
OTHER_PLAN = "c4e9a1a0-1065-4000-8000-0000000000ff"
SYSTEM = "https://request.pdhc.se/fhir/CarePlan"
NOTE_TEXT = "Vårdplan: följ upp HbA1c om tre månader. Hemlig klinisk text."


def other_care(**extra):
    b = professional("other_care", UNIT_A, user_guid="66666666-6666-4666-8666-666666666666",
                     display_name="Usk Test", session_id="sid-3")
    b["affiliations"][0]["care_organisation_guid"] = ORG_A
    b.update(extra)
    return b


class FakeRequestPlans:
    def __init__(self):
        self.plans = [{"care_plan_guid": CAREPLAN, "status": "active", "patient_guid": PATIENT,
                       "period_start": "2026-11-01T00:00:00Z",
                       "plan_definition_snapshot": {"title": "Diabetes typ 2", "version": "3"}}]
        self.down = False
        self.calls: list = []

    def __call__(self, url, headers, params):
        self.calls.append((url, dict(headers or {}), dict(params or {})))
        if self.down:
            raise requests.ConnectionError("request down")
        assert headers.get("X-API-Key") == "test-bearer"      # the person's bearer
        assert "X-Service-Key" not in headers
        rows = [p for p in self.plans if p["patient_guid"] == params.get("patient_guid")
                and (not params.get("status") or p["status"] == params["status"])]
        return FakeResponse(200, {"total": len(rows), "careplans": rows})


@pytest.fixture
def w(world, monkeypatch):
    """`world` plus request's CarePlans and eps's unit rosters (names)."""
    prev = requests.get
    world.req = FakeRequestPlans()
    world.rosters = {UNIT_A: [{"guid": PATIENT, "given_name": "Tolvan", "family_name": "Test"}]}

    def get(url, headers=None, params=None, timeout=None, allow_redirects=True):
        if url == "https://request.test/api/v1/careplans":
            return world.req(url, headers, params)
        m = re.match(r"https://eps\.test/api/v1/clinics/([^/]+)/patients$", url)
        if m:
            return FakeResponse(200, world.rosters.get(m.group(1), []))
        return prev(url, headers=headers, params=params, timeout=timeout,
                    allow_redirects=allow_redirects)
    monkeypatch.setattr(requests, "get", get)
    return world


def encounter(client, as_user, who=None):
    as_user(who or doctor())
    assert new_encounter(client).status_code == 303
    return last_target("skapad").target_id


def new_vardplan(client, enc, *, plan=CAREPLAN, text=NOTE_TEXT, adress=()):
    tok = csrf(client)
    return client.post(f"/journal/patient/{PATIENT}/vardkontakt/{enc}/vardplan",
                       data={"csrf_token": tok, "care_plan_guid": plan, "text": text,
                             "adress": list(adress)})


def note_with(client, enc, adress, text="Ring patienten om provsvaret."):
    tok = csrf(client)
    return client.post(f"/journal/patient/{PATIENT}/vardkontakt/{enc}/anteckning",
                       data={"csrf_token": tok, "text": text, "adress": list(adress)})


def cdr_posts(w, rtype="ClinicalImpression"):
    return [c for c in w.cdr.writes() if c[0] == "POST" and c[1].endswith(f"/{rtype}")]


# ================================================================ step 8: vårdplansnotering

def test_a_nurse_writes_a_care_plan_note_with_a_logical_reference(client, as_user, w):
    enc = encounter(client, as_user)
    as_user(nurse())
    r = new_vardplan(client, enc)
    assert r.status_code == 303, r.get_data(as_text=True)
    (post,) = cdr_posts(w)
    body = post[3]
    assert body["supportingInfo"] == [{"identifier": {"system": SYSTEM, "value": CAREPLAN},
                                       "display": "Diabetes typ 2 (version 3) (aktiv vårdplan)"}]
    assert "reference" not in body["supportingInfo"][0]     # never CarePlan/<id> in cdr1
    assert body["description"] == "Vårdplansnotering" and body["summary"] == NOTE_TEXT
    assert body["encounter"] == {"reference": f"Encounter/{enc}"}
    ev = last_target("skapad")
    assert (ev.post_kind, ev.agent_role, ev.target_type) == ("vardplan", "nurse",
                                                             "ClinicalImpression")
    # the plans were re-read on save, with the person's bearer, active only
    assert w.req.calls and w.req.calls[-1][2]["status"] == "active"
    row = audit_rows(action="journal_create_vardplan", outcome="served")[-1]
    assert NOTE_TEXT not in str(row.payload)


def test_the_page_shows_the_care_plan_and_the_kind(client, as_user, w):
    enc = encounter(client, as_user)
    assert new_vardplan(client, enc).status_code == 303
    n = len(w.req.calls)
    html = page(client)
    assert "Vårdplansnotering" in html and "Diabetes typ 2 (version 3) (aktiv vårdplan)" in html
    assert f"CarePlan {CAREPLAN[:8]} (request.pdhc)" in html
    assert NOTE_TEXT in html
    # #1093 inkrement 2: the plan-centred timeline NOW fetches the active care
    # plans once, to title the plan lanes (was: the page made no such call).
    assert len(w.req.calls) == n + 1


def test_the_form_page_lists_the_active_plans(client, as_user, w):
    enc = encounter(client, as_user)
    r = client.get(f"/journal/patient/{PATIENT}/vardkontakt/{enc}/vardplan")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and f'value="{CAREPLAN}"' in html
    assert 'name="text"' in html and 'name="adress" value="nurse"' in html
    w.req.down = True
    html = client.get(f"/journal/patient/{PATIENT}/vardkontakt/{enc}/vardplan").get_data(
        as_text=True)
    assert "Vårdplanerna kunde inte läsas från request.pdhc" in html
    assert 'name="care_plan_guid"' not in html


def test_a_plan_that_is_not_active_is_refused_before_cdr(client, as_user, w):
    enc = encounter(client, as_user)
    n = len(w.cdr.writes())
    r = new_vardplan(client, enc, plan=OTHER_PLAN)
    assert r.status_code == 400 and "inte en aktiv vårdplan" in r.get_data(as_text=True)
    w.req.plans[0]["status"] = "completed"
    assert new_vardplan(client, enc).status_code == 400
    assert len(w.cdr.writes()) == n
    assert JournalEvent.query.filter_by(post_kind="vardplan").count() == 0


def test_request_down_is_named_and_nothing_is_written(client, as_user, w):
    enc = encounter(client, as_user)
    n = len(w.cdr.writes())
    w.req.down = True
    r = new_vardplan(client, enc)
    assert r.status_code == 503 and "request.pdhc" in r.get_data(as_text=True)
    assert len(w.cdr.writes()) == n


def test_no_plan_chosen_is_refused(client, as_user, w):
    enc = encounter(client, as_user)
    r = new_vardplan(client, enc, plan="")
    assert r.status_code == 400 and "Välj den vårdplan" in r.get_data(as_text=True)


def test_an_su_does_not_write_a_care_plan_note(client, as_user, w):
    enc = encounter(client, as_user)
    as_user(SU)
    assert new_vardplan(client, enc).status_code == 403
    assert JournalEvent.query.filter_by(post_kind="vardplan").count() == 0


def test_not_on_a_voided_encounter(client, as_user, w):
    enc = encounter(client, as_user)
    assert act(client, "vardkontakt", enc, "makulera", 1, reason="Fel patient").status_code == 303
    r = new_vardplan(client, enc)
    assert r.status_code == 409 and "vårdplansnoteringar" in r.get_data(as_text=True)


def test_sign_needs_the_second_factor_and_a_correction_keeps_the_plan(client, as_user, w):
    enc = encounter(client, as_user)
    as_user(nurse())
    assert new_vardplan(client, enc).status_code == 303
    vp = last_target("skapad").target_id
    as_user(nurse(second_factor={"enrolled": True, "verified": False}))
    assert act(client, "anteckning", vp, "signera", 1).status_code == 403      # D4
    as_user(nurse())
    assert act(client, "anteckning", vp, "signera", 1).status_code == 303
    assert act(client, "anteckning", vp, "ratta", 1, reason="Fel intervall",
               text="Följ upp HbA1c om två månader.").status_code == 303
    v2 = w.cdr.store[("ClinicalImpression", vp)][-1]
    assert v2["meta"]["versionId"] == "2"
    assert v2["supportingInfo"][0]["identifier"]["value"] == CAREPLAN
    kinds = {e.post_kind for e in JournalEvent.query.filter_by(target_id=vp).all()}
    assert kinds == {"vardplan"}
    # only the author corrects (or an SU)
    as_user(doctor2())
    assert act(client, "anteckning", vp, "ratta", 2, reason="x", text="y").status_code == 403


def test_the_database_takes_a_nurses_care_plan_note_but_not_her_decision(app):
    def row(**over):
        d = dict(activity="skapad", target_type="ClinicalImpression", target_id=str(uuid.uuid4()),
                 target_version=1, patient_guid=PATIENT, agent_user_guid="n1",
                 agent_role="nurse", unit_guid=UNIT_A, post_kind="vardplan")
        d.update(over)
        d["target_ref"] = f"{d['target_type']}/{d['target_id']}/_history/1"
        return JournalEvent(**d)
    db.session.add(row())
    db.session.commit()
    for bad in (dict(post_kind="beslut"), dict(target_type="Encounter"),
                dict(post_kind="annat")):
        db.session.add(row(**bad))
        with pytest.raises(Exception, match="(?i)check constraint"):
            db.session.commit()
        db.session.rollback()


def test_no_web_speech_api_and_no_audio_anywhere():
    """C5 / plan §8.2: dictation is the device's own; the page records nothing."""
    root = os.path.join(os.path.dirname(__file__), "..")
    pat = re.compile(r"SpeechRecognition|getUserMedia|MediaRecorder|<audio", re.I)
    hits = []
    for sub in ("templates", "static"):
        for d, _dirs, files in os.walk(os.path.join(root, sub)):
            if "vendor" in d:
                continue
            for f in files:
                if f.endswith((".html", ".js")):
                    with open(os.path.join(d, f), encoding="utf-8", errors="replace") as fh:
                        if pat.search(fh.read()):
                            hits.append(f)
    assert hits == []


# ================================================================ step 9: addresses

def test_addresses_are_stored_with_the_post_in_one_commit(client, as_user, w):
    enc = encounter(client, as_user)
    assert note_with(client, enc, ["nurse", "other_care"]).status_code == 303
    ev = last_target("skapad")
    rows = JournalRecipient.query.filter_by(provenance_guid=ev.guid).all()
    assert sorted(r.role for r in rows) == ["nurse", "other_care"]
    assert {(r.care_unit_guid, r.post_ref, r.sender_user_guid) for r in rows} == {
        (UNIT_A, ev.target_ref, doctor()["user_guid"])}
    assert audit_rows(action="journal_create_note", outcome="served")[-1].detail[
        "addresses"] == ["nurse", "other_care"]
    assert "@sjuksköterska" in page(client)


def test_a_care_plan_note_carries_addresses_too(client, as_user, w):
    enc = encounter(client, as_user)
    assert new_vardplan(client, enc, adress=["doctor"]).status_code == 303
    (r,) = JournalRecipient.query.all()
    assert (r.role, r.post_kind) == ("doctor", "vardplan")


def test_an_unknown_address_is_refused_before_cdr(client, as_user, w):
    enc = encounter(client, as_user)
    n = len(w.cdr.writes())
    r = note_with(client, enc, ["nurse", "chef"])
    assert r.status_code == 400 and "Okänd adress: chef" in r.get_data(as_text=True)
    assert len(w.cdr.writes()) == n and JournalRecipient.query.count() == 0


def test_addresses_are_append_only(client, as_user, w):
    enc = encounter(client, as_user)
    assert note_with(client, enc, ["nurse"]).status_code == 303
    r = JournalRecipient.query.one()
    r.role = "doctor"
    with pytest.raises(AppendOnlyViolation):
        db.session.commit()
    db.session.rollback()
    for sql in ("UPDATE journal_recipient SET role='doctor'", "DELETE FROM journal_recipient"):
        with pytest.raises(Exception, match="append-only"):
            db.session.execute(text(sql))
        db.session.rollback()
    assert JournalRecipient.query.one().role == "nurse"


# ================================================================ step 9: the inbox

def addressed(client, as_user, w, roles=("nurse",)):
    enc = encounter(client, as_user)
    assert note_with(client, enc, list(roles), text=NOTE_TEXT).status_code == 303
    return JournalRecipient.query.order_by(JournalRecipient.created_at.desc()).first()


def inbox(client):
    r = client.get("/journal/inkorg")
    assert r.status_code == 200, r.get_data(as_text=True)
    return re.sub(r"\s+", " ", r.get_data(as_text=True))


def test_the_inbox_shows_header_data_only(client, as_user, w):
    rc = addressed(client, as_user, w)
    as_user(nurse())
    html = inbox(client)
    assert f'id="r-{rc.guid}"' in html
    assert "Tolvan Test" in html and "Doktor Test" in html and "@sjuksköterska" in html
    assert "oläst" in html and "Journalanteckning" in html
    assert NOTE_TEXT not in html and "HbA1c" not in html           # C6: never the text
    row = audit_rows(action="inbox_list")[-1]
    assert row.patient_guid is None                                 # plan §8.2
    assert row.detail["shown"] == 1 and row.detail["unread"] == 1
    assert row.detail["recipients"] == [rc.guid]


def test_the_sender_and_other_units_do_not_see_it(client, as_user, w):
    rc = addressed(client, as_user, w, roles=("doctor", "nurse"))
    as_user(doctor())                                     # the sender, a doctor at A
    assert rc.guid not in inbox(client)
    as_user(nurse(affiliations=[{"care_unit_guid": UNIT_B, "care_unit_name": "Enhet B",
                                 "role": "nurse"}]))
    assert "Inga poster är adresserade till dig" in inbox(client)
    as_user(doctor2())                                    # another doctor at A
    assert "@läkare" in inbox(client)


def test_spar_is_checked_per_row_and_fails_closed(client, as_user, w):
    addressed(client, as_user, w)
    as_user(nurse())
    w.eps.by_author[UNIT_A] = {"allowed": False, "zone": 2, "access_basis": None,
                               "reason": "inre_sparr"}
    html = inbox(client)
    assert "1 post visas inte" in html and "inre spärr" in html and "Tolvan" not in html
    w.eps.by_author.clear()
    w.eps.status = 502
    html = inbox(client)
    assert "1 post visas inte" in html and "fail closed" in html and "Tolvan" not in html
    assert audit_rows(action="inbox_list")[-1].detail["hidden"] == 1
    # the check was asked with the READER's unit and the person's bearer
    url, headers, body = w.eps.calls[-1]
    assert body["reader_care_unit_guid"] == UNIT_A and body["author_clinic_guid"] == UNIT_A
    assert headers["Authorization"] == "Bearer test-bearer"


def test_open_marks_read_and_goes_to_the_post(client, as_user, w):
    rc = addressed(client, as_user, w)
    as_user(nurse())
    r = client.get(f"/journal/inkorg/{rc.guid}/oppna")
    assert r.status_code == 303
    assert r.headers["Location"].endswith(f"/journal/patient/{PATIENT}#post-{rc.post_id}")
    (e,) = InboxEvent.query.all()
    assert (e.event, e.user_guid, e.post_ref, e.role) == (
        "read", nurse()["user_guid"], rc.post_ref, "nurse")
    a = audit_rows(action="inbox_read")[-1]
    assert a.patient_guid == PATIENT and a.detail["recipient"] == rc.guid
    assert "läst" in inbox(client)


def test_acknowledge_once_with_csrf(client, as_user, w):
    rc = addressed(client, as_user, w)
    as_user(nurse())
    assert client.post(f"/journal/inkorg/{rc.guid}/kvittera").status_code == 400   # no CSRF
    for _ in range(2):
        tok = csrf(client)
        assert client.post(f"/journal/inkorg/{rc.guid}/kvittera",
                           data={"csrf_token": tok}).status_code == 303
    assert InboxEvent.query.filter_by(event="acknowledged").count() == 1
    assert "kvitterad" in inbox(client)


def test_other_care_sees_and_acknowledges_but_cannot_open(client, as_user, w):
    rc = addressed(client, as_user, w, roles=("other_care",))
    as_user(other_care())
    html = inbox(client)
    assert "@övrig vårdpersonal" in html and "Öppna i journalen" not in html
    r = client.get(f"/journal/inkorg/{rc.guid}/oppna")
    assert r.status_code == 403 and InboxEvent.query.count() == 0
    tok = csrf(client)
    assert client.post(f"/journal/inkorg/{rc.guid}/kvittera",
                       data={"csrf_token": tok}).status_code == 303


def test_a_post_not_addressed_to_me_cannot_be_marked(client, as_user, w):
    rc = addressed(client, as_user, w, roles=("other_care",))
    as_user(nurse())
    tok = csrf(client)
    assert client.post(f"/journal/inkorg/{rc.guid}/las",
                       data={"csrf_token": tok}).status_code == 404
    assert client.get(f"/journal/inkorg/{uuid.uuid4()}/oppna").status_code == 404
    assert InboxEvent.query.count() == 0
    assert audit_rows(action="inbox_read", outcome="denied")


def test_a_spar_after_addressing_blocks_marking(client, as_user, w):
    rc = addressed(client, as_user, w)
    as_user(nurse())
    w.eps.by_author[UNIT_A] = {"allowed": False, "zone": 2, "access_basis": None,
                               "reason": "inre_sparr"}
    assert client.get(f"/journal/inkorg/{rc.guid}/oppna").status_code == 403
    assert InboxEvent.query.count() == 0


def test_inbox_events_are_append_only(client, as_user, w):
    rc = addressed(client, as_user, w)
    as_user(nurse())
    client.get(f"/journal/inkorg/{rc.guid}/oppna")
    for sql in ("UPDATE inbox_event SET event='acknowledged'", "DELETE FROM inbox_event"):
        with pytest.raises(Exception, match="append-only"):
            db.session.execute(text(sql))
        db.session.rollback()


def test_the_counter(client, as_user, w):
    addressed(client, as_user, w, roles=("nurse",))
    as_user(nurse())
    r = client.get("/journal/inkorg/antal")
    assert r.status_code == 200 and r.get_json()["count"] == 1
    assert audit_rows(action="inbox_count")[-1].patient_guid is None
    rc = JournalRecipient.query.one()
    client.get(f"/journal/inkorg/{rc.guid}/oppna")
    assert client.get("/journal/inkorg/antal").get_json()["count"] == 0


def test_the_inbox_is_dormant_before_the_cutover(dormant_client, as_user, services):
    as_user(nurse())
    assert dormant_client.get("/journal/inkorg").status_code == 503
    assert dormant_client.get("/journal/inkorg/antal").status_code == 503


@pytest.mark.parametrize("who,where", [
    (doctor, "/select"), (nurse, "/select"),
    (other_care, "/select"), (lambda: SU, "/select")])
def test_start_page_is_the_patient_list_by_default_1067(client, as_user, w, who, where):
    """#1067 (operator 2026-12-02): was the inbox for läkare/sjuksköterska
    (#1065 C7); the patient list is now everyone's default."""
    as_user(who())
    r = client.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith(where)


def test_start_page_is_the_picker_while_dormant(dormant_client, as_user, services):
    as_user(nurse())
    r = dormant_client.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/select")


def test_new_pages_never_link_a_page_to_the_json_api():
    """Coordinator 2026-11-30: /dashboard/patients/... is the JSON API; a page
    link to the patient's dashboard is /dashboard/view/<g>."""
    d = os.path.join(os.path.dirname(__file__), "..", "templates", "journal")
    for f in ("inbox.html", "vardplan_form.html", "_addresses.html", "patient.html",
              "_journal_post.html"):
        with open(os.path.join(d, f), encoding="utf-8") as fh:
            assert "/dashboard/patients/" not in fh.read(), f
