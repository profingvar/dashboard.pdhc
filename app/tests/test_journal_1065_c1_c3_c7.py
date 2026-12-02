"""#1065, the three remaining decisions:

C1  a care-plan note may create its vårdkontakt in the same step — same rules
    as creating one today; a note that fails AFTER the encounter was created
    says so by name and the encounter remains.
C3  functional-address roles come from sso's role register (GET
    /api/registry/roles with the person's bearer), cached, failing safe to
    the three known roles BY NAME with a log line. A new role gets inbox
    notifications only (D9).
C7  the inbox is an OPTIONAL start page for care roles other than läkare and
    sjuksköterska: a stored per-user choice, toggled on the inbox page, logged.

Through the real routes with the journal tests' fakes at the HTTP boundary.
Synthetic data only; no personnummer.
"""
from __future__ import annotations

import logging
import re

import pytest
import requests

from app.journal import address_roles
from app.journal.models import (InboxEvent, JournalEvent, JournalRecipient, UserPreference)
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    PATIENT, SU, UNIT_A, FakeResponse, app, as_user, audit_rows, client, csrf, jwho,
    professional, services)
from app.tests.test_journal_journal_1064 import (  # noqa: F401 - fixtures
    ORG_A, doctor, last_target, new_encounter, nurse, world)
from app.tests.test_journal_vardplan_inbox_1065 import (  # noqa: F401 - fixtures
    CAREPLAN, NOTE_TEXT, encounter, inbox, note_with, other_care, w)


def physio(**extra):
    b = professional("physiotherapist", UNIT_A, user_guid="77777777-7777-4777-8777-777777777777",
                     display_name="Fysio Test", session_id="sid-7")
    b["affiliations"][0]["care_organisation_guid"] = ORG_A
    b.update(extra)
    return b


PHYSIO_ROLE = {"guid": "00000000-0000-4000-8000-0000000000a1", "code": "physiotherapist",
               "display_name": "fysioterapeut", "zone": "care", "permitted_phases": []}


def post_new(client, *, vardkontakt="ny", plan=CAREPLAN, text=NOTE_TEXT, adress=(), **enc):
    tok = csrf(client)
    data = {"csrf_token": tok, "vardkontakt": vardkontakt, "care_plan_guid": plan,
            "text": text, "adress": list(adress), "klass": "AMB",
            "start": "2026-11-30T09:00", "end": "", "reason_text": "Vårdplansgenomgång"}
    data.update(enc)
    return client.post(f"/journal/patient/{PATIENT}/vardplan", data=data)


def cdr_posts(w, rtype):
    return [c for c in w.cdr.writes() if c[0] == "POST" and c[1].endswith(f"/{rtype}")]


def flat(r) -> str:
    return re.sub(r"\s+", " ", r.get_data(as_text=True))


def sso_calls(services):
    return [c for c in services.calls if c[0].endswith("/api/registry/roles")]


# ================================================================ C1

def test_c1_a_new_encounter_and_the_note_in_one_step(client, as_user, w):
    as_user(nurse())
    r = post_new(client, adress=("doctor",))
    assert r.status_code == 303, flat(r)
    (enc_post,) = cdr_posts(w, "Encounter")
    (note_post,) = cdr_posts(w, "ClinicalImpression")
    assert enc_post[3]["status"] == "in-progress"            # no end: it is ongoing
    assert enc_post[3]["serviceProvider"]["reference"] == f"Organization/{UNIT_A}"
    created = {(e.target_type, e.activity) for e in JournalEvent.query.all()}
    assert created == {("Encounter", "skapad"), ("ClinicalImpression", "skapad")}
    enc_ev = JournalEvent.query.filter_by(target_type="Encounter").one()
    note_ev = JournalEvent.query.filter_by(target_type="ClinicalImpression").one()
    assert note_post[3]["encounter"] == {"reference": f"Encounter/{enc_ev.target_id}"}
    assert (note_ev.post_kind, note_ev.encounter_guid) == ("vardplan", enc_ev.target_id)
    assert r.headers["Location"].endswith(f"#post-{note_ev.target_id}")
    row = audit_rows(action="journal_create_vardplan", outcome="served")[-1]
    assert row.detail["encounter_created"] == enc_ev.target_id
    assert row.detail["addresses"] == ["doctor"]
    assert NOTE_TEXT not in str(row.payload)


@pytest.mark.parametrize("label,over,code", [
    ("plan not active", {"plan": "c4e9a1a0-1065-4000-8000-0000000000ff"}, "care_plan"),
    ("no text", {"text": ""}, "form"),
    ("no start", {"start": ""}, "form"),
    ("bad class", {"klass": "XXX"}, "form"),
    ("end before start", {"end": "2026-11-30T08:00"}, "form"),
    ("unknown address", {"adress": ("chef",)}, "form"),
])
def test_c1_a_refusal_before_writing_leaves_no_encounter(client, as_user, w, label, over, code):
    as_user(nurse())
    r = post_new(client, **over)
    assert r.status_code == 400, label
    assert w.cdr.writes() == [] and JournalEvent.query.count() == 0, label
    assert audit_rows(action="journal_create_vardplan", outcome="denied")[-1] \
        .detail["refused"] == code
    if code == "form":                       # a malformed form never even asks request
        assert w.req.calls == [], label


def test_c1_request_down_leaves_no_encounter(client, as_user, w):
    as_user(nurse())
    w.req.down = True
    r = post_new(client)
    assert r.status_code == 503 and "request.pdhc" in flat(r)
    assert w.cdr.writes() == [] and JournalEvent.query.count() == 0


def test_c1_spar_refuses_the_encounter_too(client, as_user, w):
    as_user(nurse())
    w.eps.answer = {"allowed": False, "zone": 2, "access_basis": None, "reason": "inre_sparr"}
    assert post_new(client).status_code == 403
    assert w.cdr.writes() == [] and JournalEvent.query.count() == 0


@pytest.mark.parametrize("who", [other_care, lambda: SU])
def test_c1_only_a_journal_writer_creates_them(client, as_user, w, who):
    as_user(who())
    assert post_new(client).status_code == 403
    assert w.cdr.writes() == [] and JournalEvent.query.count() == 0


@pytest.mark.parametrize("how", ["503", "down"])
def test_c1_a_note_failing_after_the_encounter_names_the_encounter(client, as_user, w,
                                                                   monkeypatch, how):
    """Atomicity: cdr1 has no transaction across two resources, so the
    encounter is NOT rolled back. It remains, with its own event, and the
    person is told which one — never a silent orphan."""
    as_user(nurse())
    prev = requests.post

    def post(url, json=None, headers=None, timeout=None, allow_redirects=True):
        if url.endswith("/ClinicalImpression"):
            if how == "down":
                raise requests.ConnectionError("cdr went away")
            return FakeResponse(503, {"issue": [{"details": {"text": "busy"}}]})
        return prev(url, json=json, headers=headers, timeout=timeout,
                    allow_redirects=allow_redirects)
    monkeypatch.setattr(requests, "post", post)
    r = post_new(client, adress=("doctor",))
    html = flat(r)
    assert r.status_code >= 400
    enc_ev = JournalEvent.query.one()                           # the encounter, only
    assert (enc_ev.target_type, enc_ev.activity) == ("Encounter", "skapad")
    assert len(w.cdr.store) == 1                               # it is in cdr1
    assert "bara delvis" in html
    assert f"Vårdkontakten registrerades (id {enc_ev.target_id[:8]}" in html
    assert "vårdplansnoteringen sparades inte" in html and "finns kvar" in html
    assert JournalRecipient.query.count() == 0                  # no address without a note
    row = audit_rows(action="journal_create_vardplan", outcome="denied")[-1]
    assert row.detail["refused"] == "vardplan_failed_after_encounter"
    assert row.detail["encounter_created"] == enc_ev.target_id
    assert row.detail["encounter_event"] == enc_ev.guid
    assert row.detail["note_refused"] == "cdr"


def test_c1_on_an_ongoing_encounter_through_the_same_form(client, as_user, w):
    enc = encounter(client, as_user)
    as_user(nurse())
    r = post_new(client, vardkontakt=enc)
    assert r.status_code == 303, flat(r)
    assert len(cdr_posts(w, "Encounter")) == 1                 # only the first one
    assert last_target("skapad").encounter_guid == enc


def test_c1_a_bad_choice_is_refused(client, as_user, w):
    as_user(nurse())
    assert post_new(client, vardkontakt="").status_code == 400
    assert post_new(client, vardkontakt="not-a-guid").status_code == 400
    assert w.cdr.writes() == []


def test_c1_the_form_offers_ongoing_encounters_and_a_new_one(client, as_user, w):
    as_user(doctor())
    assert new_encounter(client, end="").status_code == 303     # ongoing
    ongoing = last_target("skapad").target_id
    assert new_encounter(client).status_code == 303              # completed (has an end)
    done = last_target("skapad").target_id
    as_user(nurse())
    html = flat(client.get(f"/journal/patient/{PATIENT}/vardplan"))
    assert f'value="{ongoing}" checked' in html
    assert done not in html
    assert 'value="ny"' in html and 'name="klass"' in html
    # reached from the completed encounter: that one is offered and chosen
    html = flat(client.get(f"/journal/patient/{PATIENT}/vardkontakt/{done}/vardplan"))
    assert f'value="{done}" checked' in html and "avslutad" in html


def test_c1_with_no_ongoing_encounter_new_is_preselected(client, as_user, w):
    as_user(nurse())
    html = flat(client.get(f"/journal/patient/{PATIENT}/vardplan"))
    assert 'value="ny" checked' in html
    assert "ingen pågående vårdkontakt" in html
    page = flat(client.get(f"/journal/patient/{PATIENT}"))
    assert f"/journal/patient/{PATIENT}/vardplan\"" in page     # reachable with no encounter


# ================================================================ C3

def test_c3_a_care_role_added_in_sso_becomes_an_address(client, as_user, w, services):
    services.sso_roles.append(dict(PHYSIO_ROLE))
    enc = encounter(client, as_user)
    html = flat(client.get(f"/journal/patient/{PATIENT}"))
    assert 'value="physiotherapist"' in html and "@fysioterapeut" in html
    # analysis roles are not addresses
    assert 'value="researcher"' not in html and 'value="other_analysis"' not in html
    assert note_with(client, enc, ["physiotherapist"]).status_code == 303
    rc = JournalRecipient.query.one()
    assert rc.role == "physiotherapist"
    # the physiotherapist sees it in the inbox, by the label sso gave the role ...
    as_user(physio())
    box = inbox(client)
    assert f'id="r-{rc.guid}"' in box and "@fysioterapeut" in box
    assert "Öppna i journalen" not in box
    # ... but the journal itself still opens for läkare and sjuksköterska only (D9)
    assert client.get(f"/journal/inkorg/{rc.guid}/oppna").status_code == 403
    assert client.get(f"/journal/patient/{PATIENT}").status_code == 403
    tok = csrf(client)
    assert client.post(f"/journal/inkorg/{rc.guid}/kvittera",
                       data={"csrf_token": tok}).status_code == 303
    assert InboxEvent.query.one().role == "physiotherapist"


def test_c3_seed_roles_keep_their_swedish_names(client, as_user, w):
    encounter(client, as_user)
    html = flat(client.get(f"/journal/patient/{PATIENT}"))
    for sv in ("@läkare", "@sjuksköterska", "@övrig vårdpersonal"):
        assert sv in html
    assert "Other care professional" not in html


@pytest.mark.parametrize("break_it", ["status", "no_care", "not_list", "down"])
def test_c3_sso_failing_falls_back_to_the_three_by_name_and_logs(client, as_user, w, services,
                                                                 monkeypatch, caplog,
                                                                 break_it):
    services.sso_roles.append(dict(PHYSIO_ROLE))
    if break_it == "status":
        services.sso_status = 503
    elif break_it == "no_care":
        services.sso_roles = [r for r in services.sso_roles if r["zone"] != "care"]
    elif break_it == "not_list":
        services.sso_roles = {"roles": []}
    else:
        prev = requests.get

        def get(url, **kw):
            if url.endswith("/api/registry/roles"):
                raise requests.ConnectionError("sso down")
            return prev(url, **kw)
        monkeypatch.setattr(requests, "get", get)
    enc = encounter(client, as_user)
    with caplog.at_level(logging.WARNING):
        html = flat(client.get(f"/journal/patient/{PATIENT}"))
    for code in ("doctor", "nurse", "other_care"):
        assert f'value="{code}"' in html
    assert "physiotherapist" not in html
    assert any("using the three known care roles" in m for m in caplog.messages)
    # a role the fallback does not know is refused by name, never dropped
    r = note_with(client, enc, ["physiotherapist"])
    assert r.status_code == 400 and "Okänd adress: physiotherapist" in flat(r)


def test_c3_the_register_is_cached_and_refreshed(client, as_user, w, services, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(address_roles.time, "monotonic", lambda: clock[0])
    encounter(client, as_user)
    client.get(f"/journal/patient/{PATIENT}")
    client.get(f"/journal/patient/{PATIENT}")
    assert len(sso_calls(services)) == 1
    services.sso_roles.append(dict(PHYSIO_ROLE))
    clock[0] += address_roles.TTL - 1
    assert "physiotherapist" not in flat(client.get(f"/journal/patient/{PATIENT}"))
    clock[0] += 2
    assert 'value="physiotherapist"' in flat(client.get(f"/journal/patient/{PATIENT}"))
    assert len(sso_calls(services)) == 2


def test_c3_a_failure_is_retried_sooner(client, as_user, w, services, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(address_roles.time, "monotonic", lambda: clock[0])
    services.sso_status = 502
    encounter(client, as_user)
    client.get(f"/journal/patient/{PATIENT}")
    services.sso_status = 200
    services.sso_roles.append(dict(PHYSIO_ROLE))
    clock[0] += address_roles.FAIL_TTL + 1
    assert 'value="physiotherapist"' in flat(client.get(f"/journal/patient/{PATIENT}"))


def test_c3_a_malformed_code_from_sso_is_skipped(client, as_user, w, services):
    services.sso_roles.append(dict(PHYSIO_ROLE, code="Sjuk Gymnast"))
    encounter(client, as_user)
    html = flat(client.get(f"/journal/patient/{PATIENT}"))
    assert "Sjuk Gymnast" not in html and 'value="other_care"' in html


def test_c3_asks_sso_with_the_persons_bearer_and_no_client_secret(client, as_user, w, services):
    encounter(client, as_user)
    client.get(f"/journal/patient/{PATIENT}")
    (url, headers), = sso_calls(services)
    assert url == "https://sso.test/api/registry/roles"
    assert headers["Authorization"] == "Bearer test-bearer"     # asserted again in the fake
    assert not any(k.lower().startswith("x-sso-client") for k in headers)


# ================================================================ C7

def toggle(client, on: bool):
    tok = csrf(client)
    return client.post("/journal/inkorg/startsida",
                       data={"csrf_token": tok, "inbox_start": "1" if on else "0"})


def landing(client) -> str:
    r = client.get("/")
    assert r.status_code == 302
    return r.headers["Location"]


@pytest.mark.parametrize("who", [other_care, physio])
def test_c7_another_care_role_chooses_the_inbox_as_start_page(client, as_user, w, services,
                                                              who):
    services.sso_roles.append(dict(PHYSIO_ROLE))
    as_user(who())
    assert landing(client).endswith("/select")                  # default: not the inbox
    html = inbox(client)
    assert "Använd inkorgen som startsida" in html
    r = toggle(client, True)
    assert r.status_code == 303 and r.headers["Location"].endswith("/journal/inkorg")
    assert landing(client).endswith("/journal/inkorg")
    assert "Sluta använda inkorgen som startsida" in inbox(client)
    pref = UserPreference.query.one()
    assert (pref.user_guid, pref.inbox_start) == (who()["user_guid"], True)
    assert toggle(client, False).status_code == 303
    assert landing(client).endswith("/select")
    rows = audit_rows(action="inbox_start_page")
    assert [(a.outcome, a.detail.get("inbox_start")) for a in rows] == [
        ("attempt", True), ("served", True), ("attempt", False), ("served", False)]
    assert rows[-1].detail["before"] is True and rows[-1].patient_guid is None
    assert rows[-1].user_guid == who()["user_guid"]


def test_c7_doctors_and_nurses_choose_the_inbox_like_everyone_1067(client, as_user, w):
    """#1067 (operator 2026-12-02): the patient list is the default start page
    for läkare and sjuksköterska too; the inbox stays a CHOICE (C7)."""
    for who in (doctor, nurse):
        as_user(who())
        assert landing(client).endswith("/select")
        html = inbox(client)
        assert "Inkorgen är din startsida (läkare" not in html
        assert "Använd inkorgen som startsida" in html
        assert toggle(client, True).status_code == 303
        assert landing(client).endswith("/journal/inkorg")
        assert toggle(client, False).status_code == 303
        assert landing(client).endswith("/select")


def test_c7_an_su_has_no_inbox_start(client, as_user, w):
    as_user(SU)
    assert toggle(client, True).status_code == 403
    assert UserPreference.query.count() == 0
    assert landing(client).endswith("/select")


def test_c7_needs_csrf(client, as_user, w):
    as_user(other_care())
    assert client.post("/journal/inkorg/startsida", data={"inbox_start": "1"}).status_code == 400
    assert UserPreference.query.count() == 0


def test_c7_nothing_changes_if_the_attempt_cannot_be_logged(client, as_user, w, monkeypatch):
    from app.journal import audit
    as_user(other_care())
    real = audit.write
    monkeypatch.setattr(audit, "write", lambda *a, **k: False if a[1] == "inbox_start_page"
                        else real(*a, **k))
    assert toggle(client, True).status_code == 503
    assert UserPreference.query.count() == 0


def test_c7_a_choice_lapses_with_the_last_address(client, as_user, w, services):
    """A person who chose the inbox and then lost every care-role affiliation
    lands on the picker again (an inbox with no address is empty)."""
    as_user(other_care())
    assert toggle(client, True).status_code == 303
    services.sso_roles = [r for r in services.sso_roles if r["code"] != "other_care"]
    from flask import current_app
    current_app.extensions.pop("address_roles_cache", None)
    assert landing(client).endswith("/select")
