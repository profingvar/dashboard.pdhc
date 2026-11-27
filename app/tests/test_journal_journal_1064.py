"""Stage 3 (#1055): vårdkontakt, journal note, signing — through the real routes.

cdr1 and eps are faked at the HTTP boundary (`requests.get/post/put`), never
by patching record's own client. FakeCdr behaves like cdr's record door and
FHIR read surface: it checks record's headers, assigns ids and versions,
requires If-Match on PUT (412 when stale) and keeps every version.

Done-criterion of plan §7 stage 3: a post is signed, corrected and voided and
ALL versions and events are visible; an attempt to change history is stopped
BY THE DATABASE (SQLite triggers here, Postgres in test_journal_postgres.py).
"""
from __future__ import annotations

import copy
import re
import uuid

import pytest
import requests
from sqlalchemy import text

from app.journal.append_only import AppendOnlyViolation
from app.journal import care_access, rules, second_factor
from app.journal.models import JournalEvent, db
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    BEARER, KEY, PATIENT, READ_KEY, RECORD_KEY, SU, UNIT_A, UNIT_B, FakeResponse, app,
    as_user, audit_rows, client, csrf, dormant_app, dormant_client, professional,
    services, jwho)

ORG_A = "cccccccc-0000-4000-8000-0000000000ca"
SF_OK = {"enrolled": True, "verified": True, "method": "passkey",
         "verified_at": "2026-11-25T08:00:00Z"}


def doctor(guid="11111111-1111-4111-8111-111111111111", name="Doktor Test", **extra):
    b = professional("doctor", UNIT_A, user_guid=guid, display_name=name,
                     hsa_id="SE2321000016-SYN001", legitimation="lakare",
                     second_factor=dict(SF_OK), session_id="sid-1")
    b["affiliations"][0]["care_organisation_guid"] = ORG_A
    b.update(extra)
    return b


def doctor2(**extra):
    return doctor("44444444-4444-4444-8444-444444444444", "Doktor Två", **extra)


def nurse(**extra):
    b = professional("nurse", UNIT_A, user_guid="55555555-5555-4555-8555-555555555555",
                     display_name="Syster Test", hsa_id="SE2321000016-SYN002",
                     second_factor=dict(SF_OK, method="totp"), session_id="sid-2")
    b["affiliations"][0]["care_organisation_guid"] = ORG_A
    b.update(extra)
    return b


# ---------------------------------------------------------------- fakes

class FakeCdr:
    def __init__(self):
        self.store: dict = {}           # (type, id) -> [version dicts], oldest first
        self.calls: list = []
        self.down = False
        self.force_412 = False
        self.confirm_break_glass = True

    def _ok_headers(self, h, method="GET"):
        # #1064: dashboard READS cdr1 with its read key and WRITES through the
        # record door with its own write key — never one for both.
        want = READ_KEY if method == "GET" else KEY
        return h.get("X-Source-Service") == "dashboard.pdhc" and h.get("X-Service-Key") == want \
            and h.get("X-Operator-User-Guid")

    def __call__(self, method, url, headers, body):
        h = dict(headers or {})
        path = url.split("cdr.test", 1)[1]
        self.calls.append((method, path, h, copy.deepcopy(body)))
        if self.down:
            raise requests.ConnectionError("cdr down")
        if not self._ok_headers(h, method):
            return FakeResponse(403, {"issue": [{"details": {"text": "invalid service key"}}]})
        parts = path.split("/")
        if method == "GET" and path.startswith("/api/v1/fhir/") and parts[-1] == "_history":
            t, i = parts[4], parts[5]
            vs = self.store.get((t, i))
            if not vs:
                return FakeResponse(404, {"issue": []})
            hdr = {}
            if h.get("X-Access-Basis") == "break_glass" and self.confirm_break_glass:
                hdr["X-CDR-Read-Audit-Id"] = "ra-1"
            return FakeResponse(200, {"resourceType": "Bundle", "type": "history",
                                      "entry": [{"resource": v} for v in reversed(vs)]},
                                headers=hdr)
        if path.startswith("/api/v1/record/fhir/"):
            assert h.get("X-Patient-Org-Guid") and h.get("X-Operator-User-Role")
            t = parts[5]
            assert body["resourceType"] == t
            if method == "POST":
                # like cdr's door (#1054): a body id is kept, an existing one is 409
                i = body.get("id") or str(uuid.uuid4())
                if (t, i) in self.store:
                    return FakeResponse(409, {"issue": [{"details": {"text": "exists"}}]})
                # meta.profile survives, as in cdr (test_decision_shape_1057.py)
                v = dict(copy.deepcopy(body), id=i, meta=dict(
                    body.get("meta") or {}, versionId="1", lastUpdated="2026-11-25T09:00:00Z"))
                self.store[(t, i)] = [v]
                return FakeResponse(201, v, headers={"ETag": 'W/"1"'})
            if method == "PUT" and self.force_412:
                return FakeResponse(412, {"issue": [{"details": {"text": "stale"}}]})
            if method == "PUT":
                i = parts[6]
                vs = self.store.get((t, i))
                if not vs:
                    return FakeResponse(404, {"issue": [{"details": {"text": "no"}}]})
                if not h.get("If-Match"):
                    return FakeResponse(428, {"issue": [{"details": {"text": "If-Match"}}]})
                n = len(vs)
                if h["If-Match"] != f'W/"{n}"':
                    return FakeResponse(412, {"issue": [{"details": {"text": "stale"}}]})
                v = dict(copy.deepcopy(body), id=i, meta=dict(
                    body.get("meta") or {}, versionId=str(n + 1),
                    lastUpdated="2026-11-25T10:00:00Z"))
                vs.append(v)
                return FakeResponse(200, v, headers={"ETag": f'W/"{n + 1}"'})
        raise AssertionError(f"unexpected cdr call {method} {path}")

    def writes(self):
        return [c for c in self.calls if c[0] in ("POST", "PUT")]

    def reads(self):
        return [c for c in self.calls if c[0] == "GET"]


class FakeEps:
    """eps care-access-check. `by_author[unit]` overrides the answer."""

    def __init__(self):
        self.answer = {"allowed": True, "zone": 1, "access_basis": "same_unit", "reason": None}
        self.by_author: dict = {}
        self.status = 200
        self.raise_ = None
        self.calls: list = []

    def __call__(self, url, headers, body):
        self.calls.append((url, dict(headers or {}), copy.deepcopy(body)))
        if self.raise_:
            raise self.raise_
        if self.status != 200:
            return FakeResponse(self.status, {"error": "x"})
        ans = self.by_author.get(body.get("author_clinic_guid"), self.answer)
        return FakeResponse(200, dict(ans, patient_guid=PATIENT))


@pytest.fixture
def world(app, services, monkeypatch):
    app.config["DASHBOARD_JOURNAL_WRITE_KEY"] = KEY
    cdr, eps = FakeCdr(), FakeEps()

    def get(url, headers=None, params=None, timeout=None, allow_redirects=True):
        if "cdr.test/api/v1/fhir/" in url:
            return cdr("GET", url, headers, None)
        return services(url, headers=headers, params=params, timeout=timeout,
                        allow_redirects=allow_redirects)

    def post(url, json=None, headers=None, timeout=None, allow_redirects=True):
        if url.startswith("https://cdr.test/"):
            return cdr("POST", url, headers, json)
        if url.startswith("https://eps.test/") and url.endswith("/care-access-check"):
            return eps(url, headers, json)
        raise AssertionError(f"unexpected POST {url}")

    def put(url, json=None, headers=None, timeout=None, allow_redirects=True):
        assert url.startswith("https://cdr.test/")
        return cdr("PUT", url, headers, json)

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "put", put)

    class W:
        pass
    w = W()
    w.cdr, w.eps, w.services = cdr, eps, services
    return w


# ---------------------------------------------------------------- helpers

def page(client) -> str:
    r = client.get(f"/journal/patient/{PATIENT}")
    assert r.status_code == 200, r.get_data(as_text=True)
    return re.sub(r"\s+", " ", r.get_data(as_text=True))


def new_encounter(client, **form):
    tok = csrf(client)
    data = {"csrf_token": tok, "klass": "AMB", "start": "2026-11-25T09:00",
            "end": "2026-11-25T09:30", "reason_text": "Uppföljning diabetes"}
    data.update(form)
    return client.post(f"/journal/patient/{PATIENT}/vardkontakt", data=data)


def new_note(client, enc_id, text="Mår bra. HbA1c 52."):
    tok = csrf(client)
    return client.post(f"/journal/patient/{PATIENT}/vardkontakt/{enc_id}/anteckning",
                       data={"csrf_token": tok, "text": text})


def act(client, slug, post_id, action, version, **form):
    tok = csrf(client)
    return client.post(f"/journal/patient/{PATIENT}/{slug}/{post_id}/{action}",
                       data={"csrf_token": tok, "version": str(version), **form})


def last_target(activity=None) -> JournalEvent:
    q = JournalEvent.query
    if activity:
        q = q.filter(JournalEvent.activity == activity)
    return q.order_by(JournalEvent.recorded_at.desc()).first()


def make_note(client, as_user):
    as_user(doctor())
    assert new_encounter(client).status_code == 303
    enc = last_target("skapad").target_id
    assert new_note(client, enc).status_code == 303
    note = last_target("skapad").target_id
    return enc, note


# ================================================================ the done-criterion

def test_full_chain_sign_countersign_correct_sign_void_every_version_and_event_shown(
        client, as_user, world):
    # the doctor registers the contact; the NURSE writes the note (its author)
    as_user(doctor())
    new_encounter(client)
    enc = last_target("skapad").target_id
    as_user(nurse())
    new_note(client, enc)
    note = last_target("skapad").target_id
    # nurse signs v1; doctor countersigns it
    assert act(client, "anteckning", note, "signera", 1).status_code == 303
    as_user(doctor())
    assert act(client, "anteckning", note, "kontrasignera", 1).status_code == 303
    # the nurse (author) corrects -> v2, unsigned
    as_user(nurse())
    r = act(client, "anteckning", note, "ratta", 1, text="Mår bra. HbA1c 48.",
            reason="Fel värde avskrivet")
    assert r.status_code == 303
    # the doctor signs v2; the author voids the note -> v3 entered-in-error
    as_user(doctor())
    assert act(client, "anteckning", note, "signera", 2).status_code == 303
    as_user(nurse())
    assert act(client, "anteckning", note, "makulera", 2,
               reason="Anteckningen hör till fel patient").status_code == 303

    vs = world.cdr.store[("ClinicalImpression", note)]
    assert [v["meta"]["versionId"] for v in vs] == ["1", "2", "3"]
    assert [v["status"] for v in vs] == ["completed", "completed", "entered-in-error"]
    assert [v["summary"] for v in vs] == ["Mår bra. HbA1c 52.", "Mår bra. HbA1c 48.",
                                          "Mår bra. HbA1c 48."]
    # the PUTs carried If-Match of the version acted on
    puts = [c for c in world.cdr.writes() if c[0] == "PUT"]
    assert [c[2]["If-Match"] for c in puts] == ['W/"1"', 'W/"2"']
    assert all(c[2]["X-Patient-Org-Guid"] == UNIT_A for c in world.cdr.writes())

    evs = (JournalEvent.query.filter_by(target_id=note)
           .order_by(JournalEvent.recorded_at.asc()).all())
    assert [(e.activity, e.target_version, e.agent_display) for e in evs] == [
        ("skapad", 1, "Syster Test"), ("signerad", 1, "Syster Test"),
        ("kontrasignerad", 1, "Doktor Test"), ("rattad", 2, "Syster Test"),
        ("signerad", 2, "Doktor Test"), ("makulerad", 3, "Syster Test")]
    assert evs[3].reason == "Fel värde avskrivet"
    assert [e.second_factor_method for e in evs] == [None, "totp", "passkey", "totp",
                                                     "passkey", "totp"]
    assert all(e.encounter_guid == enc for e in evs)

    html = page(client)
    # every version's text and status
    assert "Mår bra. HbA1c 52." in html and "Mår bra. HbA1c 48." in html
    assert "felaktig (makulerad eller felregistrerad)" in html
    # signing state per version
    assert "signerad av Syster Test, kontrasignerad av Doktor Test" in html
    assert re.search(r"<td>2</td>.*?<td>signerad av Doktor Test</td>", html)
    assert re.search(r"<td>3 <span class=\"muted\">\(aktuell\)</span></td>.*?<td>osignerad</td>",
                     html)
    # every event, with role, reason and second factor
    for needle in ("Rättad (ny version)", "Fel värde avskrivet", "Makulerad",
                   "Anteckningen hör till fel patient", "Kontrasignerad", "sjuksköterska",
                   "läkare", "SE2321000016-SYN002", "totp"):
        assert needle in html, needle
    # voided: no more action forms on the note
    assert f"/{PATIENT}/anteckning/{note}/signera" not in html
    # ... but the encounter still has them
    assert f"/{PATIENT}/vardkontakt/{enc}/signera" in html


def test_felregistrerad_is_distinguished_from_makulerad(client, as_user, world):
    as_user(doctor())
    new_encounter(client)
    enc = last_target("skapad").target_id
    assert act(client, "vardkontakt", enc, "felregistrera", 1,
               reason="Registrerad på fel patient").status_code == 303
    ev = last_target()
    assert (ev.activity, ev.target_version, ev.reason) == ("felregistrerad", 2,
                                                         "Registrerad på fel patient")
    assert world.cdr.store[("Encounter", enc)][-1]["status"] == "entered-in-error"
    html = page(client)
    assert "Felregistrerad" in html and 'badge bad">felregistrerad' in html


def test_encounter_body_is_r5_and_names_unit_and_professional(client, as_user, world):
    as_user(doctor())
    new_encounter(client)
    body = world.cdr.writes()[0][3]
    assert body["class"][0]["coding"][0]["code"] == "AMB"
    assert body["actualPeriod"] == {"start": "2026-11-25T09:00:00+01:00",
                                    "end": "2026-11-25T09:30:00+01:00"}
    assert "period" not in body          # R4's name; not R5
    assert body["status"] == "completed"
    assert body["serviceProvider"]["reference"] == f"Organization/{UNIT_A}"
    assert body["subject"] == {"reference": f"Patient/{PATIENT}"}


def test_correcting_an_encounter_makes_a_new_unsigned_version(client, as_user, world):
    as_user(doctor())
    new_encounter(client)
    enc = last_target("skapad").target_id
    act(client, "vardkontakt", enc, "signera", 1)
    r = act(client, "vardkontakt", enc, "ratta", 1, klass="VR", start="2026-11-25T10:00",
            end="", reason_text="Telefonkontakt", reason="Fel kontakttyp")
    assert r.status_code == 303
    v2 = world.cdr.store[("Encounter", enc)][1]
    assert v2["class"][0]["coding"][0]["code"] == "VR" and v2["status"] == "in-progress"
    html = page(client)
    assert re.search(r"<td>1</td>.*?<td>signerad av Doktor Test</td>", html)
    assert re.search(r"<td>2 <span class=\"muted\">\(aktuell\)</span></td>.*?<td>osignerad</td>",
                     html)


# ================================================================ forbidden transitions

def _refused(r, status, code, text_part):
    body = r.get_data(as_text=True)
    assert r.status_code == status, body
    assert f"<code>{code}</code>" in body, body
    assert text_part in body, body


def _no_side_effects(world, n_events, n_writes):
    assert JournalEvent.query.count() == n_events
    assert len(world.cdr.writes()) == n_writes


def test_sign_twice_by_the_same_person_is_refused(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    n, w = JournalEvent.query.count(), len(world.cdr.writes())
    _refused(act(client, "anteckning", note, "signera", 1), 409, "already_signed",
             "Du har redan signerat version 1")
    _no_side_effects(world, n, w)


def test_a_version_signed_by_someone_else_is_countersigned_not_signed_again(
        client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    as_user(nurse())
    _refused(act(client, "anteckning", note, "signera", 1), 409, "signed_by_other",
             "redan signerad av Doktor Test")


def test_countersigning_your_own_signature_is_refused(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    n = JournalEvent.query.count()
    _refused(act(client, "anteckning", note, "kontrasignera", 1), 409, "own_signature",
             "din egen signering")
    assert JournalEvent.query.count() == n


def test_a_nurse_may_not_countersign(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    as_user(nurse())
    _refused(act(client, "anteckning", note, "kontrasignera", 1), 403, "countersign_role",
             "Endast läkare får kontrasignera")


def test_an_unsigned_version_cannot_be_countersigned(client, as_user, world):
    enc, note = make_note(client, as_user)
    as_user(doctor2())
    _refused(act(client, "anteckning", note, "kontrasignera", 1), 409, "not_signed",
             "inte signerad")


def test_countersign_twice_is_refused(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    as_user(doctor2())
    assert act(client, "anteckning", note, "kontrasignera", 1).status_code == 303
    _refused(act(client, "anteckning", note, "kontrasignera", 1), 409,
             "already_countersigned", "redan kontrasignerat")


@pytest.mark.parametrize("action,form", [
    ("signera", {}), ("kontrasignera", {}), ("ratta", {"text": "x", "reason": "y"}),
    ("makulera", {"reason": "igen"}), ("felregistrera", {"reason": "igen"})])
def test_nothing_can_be_done_to_a_voided_post(client, as_user, world, action, form):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    act(client, "anteckning", note, "makulera", 1, reason="Fel patient")
    as_user(doctor2())
    n, w = JournalEvent.query.count(), len(world.cdr.writes())
    _refused(act(client, "anteckning", note, action, 2, **form), 409, "voided",
             "Posten är makulerad")
    _no_side_effects(world, n, w)


def test_no_new_note_on_a_voided_encounter(client, as_user, world):
    as_user(doctor())
    new_encounter(client)
    enc = last_target("skapad").target_id
    act(client, "vardkontakt", enc, "makulera", 1, reason="Fel")
    w = len(world.cdr.writes())
    _refused(new_note(client, enc), 409, "voided", "nya anteckningar kan inte skrivas")
    assert len(world.cdr.writes()) == w


def test_a_superseded_version_cannot_be_signed(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "ratta", 1, text="Ny text", reason="Tillägg")
    _refused(act(client, "anteckning", note, "signera", 1), 409, "stale_version",
             "Version 1 är inte den aktuella (aktuell är version 2)")


@pytest.mark.parametrize("action", ["ratta", "makulera", "felregistrera"])
def test_a_reason_is_required(client, as_user, world, action):
    enc, note = make_note(client, as_user)
    n, w = JournalEvent.query.count(), len(world.cdr.writes())
    r = act(client, "anteckning", note, action, 1, text="Ändrad", reason="  ")
    _refused(r, 400, "reason_required", "Ange")
    _no_side_effects(world, n, w)


def test_a_correction_that_changes_nothing_is_refused(client, as_user, world):
    enc, note = make_note(client, as_user)
    _refused(act(client, "anteckning", note, "ratta", 1, text="Mår bra. HbA1c 52.",
                 reason="ingen"), 400, "no_change", "ändrar ingenting")


def test_a_note_needs_an_encounter_of_this_patient(client, as_user, world):
    as_user(doctor())
    _refused(new_note(client, str(uuid.uuid4())), 404, "no_post", "finns inte i journalen")
    assert world.cdr.writes() == []


def test_a_stale_if_match_is_a_swedish_conflict_and_no_event(client, as_user, world):
    """Someone else wrote a new version between our history read and our PUT:
    cdr answers 412, and record registers nothing."""
    enc, note = make_note(client, as_user)
    world.cdr.force_412 = True
    n = JournalEvent.query.count()
    _refused(act(client, "anteckning", note, "ratta", 1, text="x", reason="y"), 409,
             "cdr_refused", "Posten har ändrats sedan du öppnade den")
    assert JournalEvent.query.count() == n


def test_su_reads_but_does_not_write(client, as_user, world):
    make_note(client, as_user)
    as_user(SU)
    html = page(client)
    assert "Mår bra. HbA1c 52." in html
    assert "men inte skapa, signera eller kontrasignera" in html
    _refused(new_encounter(client), 403, "role", "inte skapa eller signera")


def test_post_without_csrf_is_refused(client, as_user, world):
    as_user(doctor())
    r = client.post(f"/journal/patient/{PATIENT}/vardkontakt",
                    data={"klass": "AMB", "start": "2026-11-25T09:00"})
    _refused(r, 400, "csrf", "Formuläret har gått ut")
    assert world.cdr.writes() == []


# ================================================================ second factor (D4)

SF_CASES = [
    ("verified", {"second_factor": dict(SF_OK)}, True),
    ("absent", {}, False),
    ("not a dict", {"second_factor": True}, False),
    ("enrolled, not verified", {"second_factor": dict(SF_OK, verified=False)}, False),
    ("not enrolled", {"second_factor": {"enrolled": False, "verified": False}}, False),
    ("verified as a string", {"second_factor": dict(SF_OK, verified="true")}, False),
    ("verified as 1", {"second_factor": dict(SF_OK, verified=1)}, False),
    ("verified without method", {"second_factor": dict(SF_OK, method="")}, False),
]
REAL_SF = second_factor.check


@pytest.mark.parametrize("label,blob,ok", SF_CASES, ids=[c[0] for c in SF_CASES])
def test_second_factor_gate(label, blob, ok):
    r = second_factor.check(blob)
    assert r.ok is ok
    if ok:
        assert r.method == "passkey" and r.verified_at == "2026-11-25T08:00:00Z"
    else:
        assert "andra faktor" in r.message and "SSO" in r.message


def test_second_factor_messages_say_what_to_do():
    assert "ingen andra faktor registrerad" in second_factor.check(
        {"second_factor": {"enrolled": False, "verified": False}}).message
    assert "registrerad i SSO" in second_factor.check(
        {"second_factor": dict(SF_OK, verified=False)}).message


def _sf_truthy(blob):
    sf = (blob or {}).get("second_factor")
    if isinstance(sf, dict) and sf.get("verified") and sf.get("method"):
        return second_factor.SecondFactor(True, method=str(sf["method"]))
    return REAL_SF(blob)


def _sf_absent_passes(blob):
    if "second_factor" not in (blob or {}):
        return second_factor.SecondFactor(True, method="none")
    return REAL_SF(blob)


@pytest.mark.parametrize("mutant", [_sf_truthy, _sf_absent_passes])
def test_mutation_control_second_factor_table(mutant):
    def passes(fn):
        return all(fn(b).ok is ok for _l, b, ok in SF_CASES)
    assert passes(REAL_SF)
    assert not passes(mutant)


@pytest.mark.parametrize("sf", [None, dict(SF_OK, verified=False)])
@pytest.mark.parametrize("action,form", [
    ("signera", {}), ("ratta", {"text": "ny", "reason": "r"}), ("makulera", {"reason": "r"}),
    ("felregistrera", {"reason": "r"})])
def test_second_factor_refusal_through_the_route(client, as_user, world, sf, action, form):
    enc, note = make_note(client, as_user)
    blob = doctor()
    if sf is None:
        blob.pop("second_factor")
    else:
        blob["second_factor"] = sf
    as_user(blob)
    n, w = JournalEvent.query.count(), len(world.cdr.writes())
    _refused(act(client, "anteckning", note, action, 1, **form), 403, "second_factor",
             "andra faktor")
    _no_side_effects(world, n, w)


def test_countersign_needs_the_second_factor_too(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    as_user(doctor2(second_factor={"enrolled": True, "verified": False}))
    _refused(act(client, "anteckning", note, "kontrasignera", 1), 403, "second_factor",
             "andra faktor")


def test_creating_a_post_does_not_need_the_second_factor(client, as_user, world):
    b = doctor()
    b.pop("second_factor")
    as_user(b)
    assert new_encounter(client).status_code == 303
    assert last_target().second_factor_method is None


# ================================================================ lifecycle rules (pure)

ME, OTHER = "me", "other"


def _post(events=(), versions=((1, "completed"),), typ="ClinicalImpression"):
    return {"type": typ, "versions": [{"version": v, "status": s} for v, s in versions],
            "events": [{"activity": a, "target_version": v, "agent_user_guid": u,
                        "agent_display": u} for a, v, u in events]}


RULE_CASES = [
    # (label, action, post, role, version, expected code or None)
    ("sign v1", "signerad", _post(), "nurse", 1, None),
    ("sign twice", "signerad", _post([("signerad", 1, ME)]), "doctor", 1, "already_signed"),
    ("sign other's", "signerad", _post([("signerad", 1, OTHER)]), "doctor", 1, "signed_by_other"),
    ("sign old version", "signerad", _post(versions=((1, "completed"), (2, "completed"))),
     "doctor", 1, "stale_version"),
    ("sign new version after correction",
     "signerad", _post([("signerad", 1, ME), ("rattad", 2, ME)],
                       versions=((1, "completed"), (2, "completed"))), "doctor", 2, None),
    ("countersign", "kontrasignerad", _post([("signerad", 1, OTHER)]), "doctor", 1, None),
    ("countersign own", "kontrasignerad", _post([("signerad", 1, ME)]), "doctor", 1,
     "own_signature"),
    ("countersign as nurse", "kontrasignerad", _post([("signerad", 1, OTHER)]), "nurse", 1,
     "countersign_role"),
    ("countersign unsigned", "kontrasignerad", _post(), "doctor", 1, "not_signed"),
    ("countersign twice", "kontrasignerad",
     _post([("signerad", 1, OTHER), ("kontrasignerad", 1, ME)]), "doctor", 1,
     "already_countersigned"),
    ("countersign a signature of an OLD version", "kontrasignerad",
     _post([("signerad", 1, OTHER)], versions=((1, "completed"), (2, "completed"))),
     "doctor", 2, "not_signed"),
    # operator 2026-11-25: correct/void/felregistrera = the author or an SU
    ("author corrects", "rattad", _post([("skapad", 1, ME)]), "nurse", 1, None),
    ("author voids", "makulerad", _post([("skapad", 1, ME)]), "doctor", 1, None),
    ("author felregistrerar", "felregistrerad", _post([("skapad", 1, ME)]), "nurse", 1, None),
    ("non-author corrects", "rattad", _post([("skapad", 1, OTHER)]), "doctor", 1, "not_author"),
    ("non-author voids", "makulerad", _post([("skapad", 1, OTHER)]), "doctor", 1,
     "not_author"),
    ("non-author felregistrerar", "felregistrerad", _post([("skapad", 1, OTHER)]), "nurse", 1,
     "not_author"),
    ("signer is not author", "rattad", _post([("skapad", 1, OTHER), ("signerad", 1, ME)]),
     "doctor", 1, "not_author"),
    ("no skapad event: only SU", "rattad", _post(), "doctor", 1, "not_author"),
    ("su corrects", "rattad", _post([("skapad", 1, OTHER)]), "su_admin", 1, None),
    ("su voids", "makulerad", _post([("skapad", 1, OTHER)]), "su_admin", 1, None),
    ("su felregistrerar", "felregistrerad", _post([("skapad", 1, OTHER)]), "su_admin", 1, None),
    ("su countersigns", "kontrasignerad", _post([("signerad", 1, OTHER)]), "su_admin", 1,
     "role"),
    ("su on stale version", "rattad", _post(versions=((1, "x"), (2, "completed"))),
     "su_admin", 1, "stale_version"),
    ("act on voided", "signerad", _post([("makulerad", 2, OTHER)],
                                        versions=((1, "completed"), (2, "entered-in-error"))),
     "doctor", 2, "voided"),
    ("act on felregistrerad", "rattad", _post([("felregistrerad", 2, OTHER)],
                                              versions=((1, "completed"),
                                                        (2, "entered-in-error"))),
     "doctor", 2, "voided"),
    ("cdr says entered-in-error, no event", "makulerad",
     _post(versions=((1, "entered-in-error"),)), "doctor", 1, "voided"),
    ("other role", "signerad", _post(), "other", 1, "role"),
    ("su signs", "signerad", _post(), "su_admin", 1, "role"),
    ("su writes a note", "note", _post(typ="Encounter"), "su_admin", None, "role"),
    ("note on encounter", "note", _post(typ="Encounter"), "nurse", None, None),
    ("note on a note", "note", _post(), "nurse", None, "note_needs_encounter"),
    ("note on voided encounter", "note", _post([("makulerad", 2, OTHER)], typ="Encounter",
                                                versions=((1, "x"), (2, "entered-in-error"))),
     "nurse", None, "voided"),
]
REAL_RULES = rules.refusal


def _rules_table_passes(fn) -> bool:
    for _l, action, post, role, version, code in RULE_CASES:
        r = fn(action, post, {"user_guid": ME, "role": role}, version)
        if (r.code if r else None) != code:
            return False
    return True


@pytest.mark.parametrize("label,action,post,role,version,code", RULE_CASES,
                         ids=[c[0] for c in RULE_CASES])
def test_rules(label, action, post, role, version, code):
    r = rules.refusal(action, post, {"user_guid": ME, "role": role}, version)
    assert (r.code if r else None) == code
    if r:
        assert r.message and r.status in (400, 403, 404, 409)


def _m_allow_own_countersign(action, post, actor, version):
    r = REAL_RULES(action, post, actor, version)
    return None if r and r.code == "own_signature" else r


def _m_nurse_countersigns(action, post, actor, version):
    r = REAL_RULES(action, post, actor, version)
    return None if r and r.code == "countersign_role" else r


def _m_signature_survives_correction(action, post, actor, version):
    # a signature on ANY version counts for the current one
    if action == "kontrasignerad":
        p = dict(post, events=[dict(e, target_version=version) for e in post["events"]])
        return REAL_RULES(action, p, actor, version)
    return REAL_RULES(action, post, actor, version)


def _m_voided_by_event_only(action, post, actor, version):
    p = dict(post, versions=[dict(v, status="completed") for v in post["versions"]])
    return REAL_RULES(action, p, actor, version)


def _m_any_version(action, post, actor, version):
    r = REAL_RULES(action, post, actor, version)
    return None if r and r.code == "stale_version" else r


def _m_anyone_corrects(action, post, actor, version):
    r = REAL_RULES(action, post, actor, version)
    return None if r and r.code == "not_author" else r


def _m_signer_counts_as_author(action, post, actor, version):
    p = dict(post, events=[dict(e, activity="skapad") if e["activity"] == "signerad" else e
                           for e in post["events"]])
    return REAL_RULES(action, p, actor, version)


def _m_su_everything(action, post, actor, version):
    if actor.get("role") == "su_admin":
        return REAL_RULES(action, post, dict(actor, role="doctor"), version)
    return REAL_RULES(action, post, actor, version)


@pytest.mark.parametrize("mutant", [_m_anyone_corrects, _m_signer_counts_as_author,
                                    _m_su_everything,
                                    _m_allow_own_countersign, _m_nurse_countersigns,
                                    _m_signature_survives_correction, _m_voided_by_event_only,
                                    _m_any_version])
def test_mutation_control_rules_table(mutant):
    assert _rules_table_passes(REAL_RULES)
    assert not _rules_table_passes(mutant)


# ================================================================ care access (spärr, #406)

CA_CASES = [
    ("allowed", 200, {"allowed": True, "access_basis": "same_unit"}, "allowed"),
    ("inre spärr", 200, {"allowed": False, "access_basis": None, "reason": "inre_sparr"},
     "denied"),
    ("emergency", 200, {"allowed": True, "access_basis": "emergency",
                        "emergency_access_guid": "ea-1"}, "allowed"),
    ("allowed without basis", 200, {"allowed": True}, "undetermined"),
    ("allowed as string", 200, {"allowed": "true", "access_basis": "x"}, "undetermined"),
    ("401", 401, {"error": "User not found in local system"}, "undetermined"),
    ("500", 500, {"error": "x"}, "undetermined"),
    ("not json", 200, None, "undetermined"),
    ("404", 404, {"error": "patient not found"}, "not_found"),
]


def _ca_outcome(fn, status, body):
    try:
        return "allowed" if fn(status, body).allowed else "denied"
    except care_access.Undetermined:
        return "undetermined"
    except care_access.PatientNotFound:
        return "not_found"


@pytest.mark.parametrize("label,status,body,outcome", CA_CASES, ids=[c[0] for c in CA_CASES])
def test_care_access_interpretation(label, status, body, outcome):
    assert _ca_outcome(care_access.interpret, status, body) == outcome


def _ca_fail_open(status, body):
    try:
        return care_access.interpret(status, body)
    except care_access.Undetermined:
        return care_access.CareAccess(True, basis="assumed")


def test_mutation_control_care_access_fail_open_is_caught():
    assert all(_ca_outcome(care_access.interpret, s, b) == o for _l, s, b, o in CA_CASES)
    assert not all(_ca_outcome(_ca_fail_open, s, b) == o for _l, s, b, o in CA_CASES)


def test_care_access_is_asked_with_reader_and_author_unit_and_the_bearer(client, as_user,
                                                                         world):
    make_note(client, as_user)
    url, headers, body = world.eps.calls[-1]
    assert url == f"https://eps.test/api/v1/patients/{PATIENT}/care-access-check"
    assert headers["Authorization"] == "Bearer test-bearer"
    assert body == {"reader_care_unit_guid": UNIT_A, "reader_care_organisation_guid": ORG_A,
                    "author_clinic_guid": UNIT_A, "author_caregiver_guid": ORG_A}


def test_a_post_under_sparr_is_hidden_and_never_read_from_cdr(client, as_user, world):
    enc, note = make_note(client, as_user)
    # The reader now opens the patient from unit B; the posts were written at A.
    world.services.patient_units = [UNIT_A, UNIT_B]
    reader = doctor2()
    reader["affiliations"] = [{"care_unit_guid": UNIT_B, "care_unit_name": "Enhet B",
                               "role": "doctor", "care_organisation_guid": ORG_A}]
    as_user(reader)
    world.eps.by_author[UNIT_A] = {"allowed": False, "access_basis": None, "zone": 2,
                                   "reason": "inre_sparr"}
    reads = len(world.cdr.reads())
    html = page(client)
    assert "2 poster från andra vårdenheter visas inte" in html and "inre spärr" in html
    assert "Mår bra" not in html
    assert len(world.cdr.reads()) == reads          # nothing fetched for hidden posts
    n, w = JournalEvent.query.count(), len(world.cdr.writes())
    _refused(act(client, "vardkontakt", enc, "signera", 1), 403, "care_access",
             "inre spärr")
    _refused(new_note(client, enc), 403, "care_access", "inre spärr")
    _no_side_effects(world, n, w)


def test_emergency_access_reads_as_break_glass_and_requires_cdr_confirmation(
        client, as_user, world):
    make_note(client, as_user)
    world.eps.answer = {"allowed": True, "zone": 2, "access_basis": "emergency",
                        "emergency_access_guid": "ea-77"}
    html = page(client)
    assert "Nödöppning gäller" in html and "Mår bra" in html
    h = world.cdr.reads()[-1][2]
    assert h["X-Access-Basis"] == "break_glass" and "ea-77" in h["X-Break-Glass-Reason"]
    # cdr did not confirm the break-glass audit row -> not shown
    world.cdr.confirm_break_glass = False
    html = page(client)
    assert "Mår bra" not in html and "cdr1 svarade inte" in html


@pytest.mark.parametrize("failure", ["500", "raise", "401"])
def test_care_access_fails_closed(client, as_user, world, failure):
    enc, note = make_note(client, as_user)
    if failure == "raise":
        world.eps.raise_ = requests.ConnectionError("eps down")
    else:
        world.eps.status = int(failure)
    reads, n, w = len(world.cdr.reads()), JournalEvent.query.count(), len(world.cdr.writes())
    html = page(client)
    assert "Spärrkontrollen i patientregistret (eps) kunde inte göras" in html
    assert "Mår bra" not in html
    assert len(world.cdr.reads()) == reads
    _refused(act(client, "anteckning", note, "signera", 1), 503, "care_access_undetermined",
             "fail closed")
    _refused(new_encounter(client), 503, "care_access_undetermined", "fail closed")
    _no_side_effects(world, n, w)
    row = audit_rows(action="open_journal")[-1]
    assert row.detail.get("journal") == "care_access_undetermined"


# ================================================================ cdr configuration / outage

def test_unset_key_refuses_by_name(client, as_user, world, app):
    make_note(client, as_user)
    app.config["DASHBOARD_JOURNAL_WRITE_KEY"] = ""
    calls = len(world.cdr.calls)
    _refused(new_encounter(client), 503, "cdr_not_configured", "DASHBOARD_JOURNAL_WRITE_KEY")
    assert len(world.cdr.calls) == calls                 # refused before any cdr call
    assert "Mår bra" in page(client)                     # reads use the READ key: still shown
    calls = len(world.cdr.calls)
    app.config["DASHBOARD_PDHC_SERVICE_KEY"] = ""
    assert "DASHBOARD_PDHC_SERVICE_KEY är inte satt" in page(client)
    _refused(new_encounter(client), 503, "cdr_not_configured", "DASHBOARD_PDHC_SERVICE_KEY")
    assert len(world.cdr.calls) == calls
    assert len(world.cdr.calls) == calls


def test_cdr_down_is_named_and_writes_nothing(client, as_user, world):
    enc, note = make_note(client, as_user)
    world.cdr.down = True
    n = JournalEvent.query.count()
    assert "cdr1 svarade inte" in page(client)
    _refused(act(client, "anteckning", note, "signera", 1), 503, "cdr", "cdr1 svarade inte")
    assert JournalEvent.query.count() == n


def test_a_cdr_version_without_an_event_is_flagged(client, as_user, world):
    enc, note = make_note(client, as_user)
    vs = world.cdr.store[("ClinicalImpression", note)]
    vs.append(dict(vs[0], meta={"versionId": "2"}, summary="skrivet utanför record"))
    html = page(client)
    assert "Versionen saknar händelse i journalen" in html


# ================================================================ audit

def test_every_write_is_audited_before_and_after_with_its_action(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    act(client, "anteckning", note, "signera", 1)        # refused: already signed
    rows = [(r.action, r.outcome, r.status) for r in audit_rows()]
    assert ("journal_create_encounter", "attempt", 0) in rows
    assert ("journal_create_encounter", "served", 303) in rows
    assert ("journal_create_note", "served", 303) in rows
    acts = [r for r in rows if r[0] == "journal_action"]
    assert acts == [("journal_action", "attempt", 0), ("journal_action", "served", 303),
                    ("journal_action", "attempt", 0), ("journal_action", "denied", 409)]
    denied, = audit_rows(action="journal_action", outcome="denied")
    assert denied.detail["refused"] == "already_signed"
    served, = audit_rows(action="journal_action", outcome="served")
    assert served.detail["activity"] == "signerad" and "/_history/1" in served.detail["target"]


def test_a_write_that_cannot_be_logged_is_not_made(client, as_user, world, monkeypatch):
    as_user(doctor())
    from app.journal import audit
    monkeypatch.setattr(audit, "write", lambda *a, **k: False)
    r = new_encounter(client)
    assert r.status_code == 503
    assert world.cdr.writes() == [] and JournalEvent.query.count() == 0


def test_the_patient_page_read_is_audited_with_journal_counts(client, as_user, world):
    make_note(client, as_user)
    page(client)
    row = audit_rows(action="open_journal")[-1]
    assert row.detail["journal_posts"] == 2 and row.detail["journal_hidden"] == 0
    # cdr was asked on behalf of the professional
    h = world.cdr.reads()[-1][2]
    assert h["X-Operator-User-Guid"] == doctor()["user_guid"]
    assert h["X-Operator-Session-Id"] == "sid-1"


# ================================================================ append-only in the DATABASE

def _a_signed_note(client, as_user):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    return note


@pytest.mark.parametrize("sql", [
    "UPDATE journal_provenance SET agent_display='Någon annan'",
    "UPDATE journal_provenance SET target_version=2",
    "DELETE FROM journal_provenance",
    "DELETE FROM journal_provenance WHERE activity='signerad'"])
def test_changing_history_is_stopped_by_the_database(client, as_user, world, sql):
    _a_signed_note(client, as_user)
    before = [(e.guid, e.activity, e.agent_display) for e in JournalEvent.query.all()]
    with pytest.raises(Exception, match="append-only"):
        db.session.execute(text(sql))
        db.session.commit()
    db.session.rollback()
    assert [(e.guid, e.activity, e.agent_display) for e in JournalEvent.query.all()] == before


def test_orm_update_and_delete_refused(client, as_user, world):
    _a_signed_note(client, as_user)
    e = JournalEvent.query.filter_by(activity="signerad").one()
    e.reason = "efterhand"
    with pytest.raises(AppendOnlyViolation):
        db.session.commit()
    db.session.rollback()
    db.session.delete(JournalEvent.query.filter_by(activity="signerad").one())
    with pytest.raises(AppendOnlyViolation):
        db.session.commit()
    db.session.rollback()


def _row(**over):
    d = {"guid": str(uuid.uuid4()), "recorded_at": "2026-11-25 10:00:00", "activity": "signerad",
         "target_type": "Encounter", "target_id": "e1", "target_version": 1,
         "target_ref": "Encounter/e1/_history/1", "patient_guid": PATIENT,
         "agent_user_guid": "u1", "agent_role": "doctor", "unit_guid": UNIT_A,
         "second_factor_method": "passkey", "reason": None}
    d.update(over)
    return d


def _insert(d):
    cols = ", ".join(d)
    vals = ", ".join(f":{k}" for k in d)
    db.session.execute(text(f"INSERT INTO journal_provenance ({cols}) VALUES ({vals})"), d)
    db.session.commit()


@pytest.mark.parametrize("label,over", [
    ("target not version-specific", {"target_ref": "Encounter/e1"}),
    ("target ref and version disagree", {"target_ref": "Encounter/e1/_history/2"}),
    ("rattad without reason", {"activity": "rattad", "reason": None}),
    ("makulerad with blank reason", {"activity": "makulerad", "reason": "   "}),
    ("felregistrerad without reason", {"activity": "felregistrerad"}),
    ("signerad without second factor", {"second_factor_method": None}),
    ("unknown activity", {"activity": "raderad"}),
    ("role other", {"agent_role": "other"}),
    ("su signs", {"agent_role": "su_admin", "unit_guid": None}),
    ("doctor without unit", {"activity": "rattad", "reason": "r", "unit_guid": None}),
])
def test_the_database_refuses_a_malformed_event(app, label, over):
    with pytest.raises(Exception, match="(?i)constraint|check"):
        _insert(_row(**over))
    db.session.rollback()
    assert JournalEvent.query.count() == 0


def test_the_database_accepts_an_su_correction_without_a_unit(app):
    _insert(_row(activity="makulerad", reason="r", agent_role="su_admin", unit_guid=None))
    assert JournalEvent.query.one().agent_role == "su_admin"


def test_the_database_refuses_the_same_person_signing_the_same_version_twice(app):
    _insert(_row())
    with pytest.raises(Exception, match="(?i)unique"):
        _insert(_row())
    db.session.rollback()
    _insert(_row(agent_user_guid="u2"))          # someone else: a different row
    assert JournalEvent.query.count() == 2


def test_migration_jrnl1064a_installs_the_same_checks_and_triggers():
    """#1064: ONE revision creates the three tables in record's final form."""
    import importlib
    from app.journal.append_only import ddl_for
    from app.journal.models import PROVENANCE_CHECKS
    m = importlib.import_module("app.migrations.versions.2026_11_27_journal_1064")
    assert m.revision == "jrnl1064a" and len(m.revision) <= 32
    assert m.down_revision == "drop0719cache01"
    ddl = "\n".join(ddl_for("journal_provenance", "postgresql"))
    assert "BEFORE UPDATE OR DELETE ON journal_provenance" in ddl
    assert "BEFORE TRUNCATE ON journal_provenance" in ddl
    assert "(dashboard.pdhc)" in ddl
    assert {n for n, _ in PROVENANCE_CHECKS} == {
        "ck_jprov_activity", "ck_jprov_target_versioned", "ck_jprov_reason",
        "ck_jprov_second_factor", "ck_jprov_role", "ck_jprov_su_actions", "ck_jprov_unit",
        "ck_jprov_vidimerad", "ck_jprov_kind", "ck_jprov_beslut_role"}
    assert m.JOURNAL_TABLES == ("journal_provenance", "journal_task", "vidimering_cursor",
                                "journal_cutover")


# ================================================================ FHIR Provenance (JournalSignering)

def _assert_journal_signering(p: dict):
    """The profile's rules (ig/input/fsh/stod.fsh), asserted element by element."""
    assert p["resourceType"] == "Provenance"
    assert p["meta"]["profile"] == ["https://record.pdhc.se/fhir/StructureDefinition/journal-signering"]
    assert len(p["target"]) >= 1
    assert all("/_history/" in t["reference"] for t in p["target"])          # signering-1
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", p["recorded"])
    c = p["activity"]["coding"]
    assert len(c) == 1 and c[0]["system"] == \
        "https://record.pdhc.se/fhir/CodeSystem/journal-aktivitet"
    assert c[0]["code"] in ("skapad", "rattad", "signerad", "kontrasignerad", "vidimerad",
                            "makulerad", "felregistrerad")
    assert re.fullmatch(r"Patient/[0-9a-f-]{36}", p["patient"]["reference"])
    assert len(p["agent"]) >= 1
    for a in p["agent"]:
        assert a["type"]["coding"][0]["system"] == \
            "http://terminology.hl7.org/CodeSystem/provenance-participant-type"
        assert a["who"]["type"] in ("PractitionerRole", "Device")
    assert "signature" not in p                                              # D4 pilot
    # only elements R5 Provenance has (the HL7 validator rejected `why`)
    assert set(p) <= {"resourceType", "id", "meta", "text", "extension", "target",
                      "occurredDateTime", "recorded", "activity", "patient", "encounter",
                      "agent"}
    assert p["text"]["div"].startswith('<div xmlns="http://www.w3.org/1999/xhtml">')
    assert "secret" not in str(p).lower()


def test_provenance_api_returns_valid_journal_signering(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    act(client, "anteckning", note, "ratta", 1, text="Ny", reason="Fel siffra")
    as_user(doctor2())
    act(client, "anteckning", note, "signera", 2)
    b = client.get(f"/api/v1/journal/patients/{PATIENT}/provenance").get_json()
    assert b["resourceType"] == "Bundle" and b["total"] == 5
    for e in b["entry"]:
        _assert_journal_signering(e["resource"])
    acts = [e["resource"]["activity"]["coding"][0]["code"] for e in b["entry"]]
    assert acts == ["skapad", "skapad", "signerad", "rattad", "signerad"]
    rattad = b["entry"][3]["resource"]
    assert rattad["target"] == [{"reference": f"ClinicalImpression/{note}/_history/2"}]
    assert "why" not in rattad            # not an R5 element (the validator rejects it)
    assert rattad["extension"] == [{
        "url": "http://hl7.org/fhir/4.0/StructureDefinition/extension-Provenance.reason",
        "valueCodeableConcept": {"text": "Fel siffra"}}]
    assert "skäl: Fel siffra" in rattad["text"]["div"]
    assert "andra faktor (passkey)" in rattad["text"]["div"]
    assert rattad["encounter"] == {"reference": f"Encounter/{enc}"}
    who = b["entry"][2]["resource"]["agent"][0]["who"]
    assert who["identifier"] == {"system": "urn:oid:1.2.752.129.2.1.4.1",
                                 "value": "SE2321000016-SYN001"}


def test_countersignature_agent_is_an_attester(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    as_user(doctor2())
    act(client, "anteckning", note, "kontrasignera", 1)
    p = last_target("kontrasignerad").to_fhir()
    assert p["agent"][0]["type"]["coding"][0]["code"] == "attester"


# ================================================================ the extract (stage 6b)

def test_patient_extract_api_lists_every_signing_event(client, as_user, world):
    """#1064: record_part._journal_events moved behind GET /api/v1/patient-extract."""
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    act(client, "anteckning", note, "makulera", 1, reason="Fel patient")
    r = client.get(f"/api/v1/patient-extract/{PATIENT}")
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body["schema"] == "pdhc.patient-extract/1" and body["patient_guid"] == PATIENT
    assert body["service"] == "dashboard.pdhc" and body["complete"] is True
    sec = next(s for s in body["sections"] if s["key"] == "journal_events")
    assert sec["count"] == 4
    texts = [i["versions"][0]["summary_sv"] for i in sec["items"]]
    assert texts[2].startswith("Signerad: journalanteckning version 1")
    assert "Skäl: Fel patient" in texts[3] and "version 2" in texts[3]
    assert "andra faktor (passkey)" in texts[2]
    for i in sec["items"]:
        assert i["versions"][0]["author"]["service"] == "dashboard.pdhc"
        _assert_journal_signering(i["versions"][0]["fhir"])
    # (the PDF test stays in record.pdhc: the PDF is made there)


# ================================================================ author or SU (operator 2026-11-25)

SU2F = dict(SU, second_factor=dict(SF_OK), session_id="sid-su")
FORMS = {"ratta": {"text": "Rättad av {who}", "reason": "Fel"},
         "makulera": {"reason": "Fel patient"},
         "felregistrera": {"reason": "Fel registrerad"}}
ACTIVITY = {"ratta": "rattad", "makulera": "makulerad", "felregistrera": "felregistrerad"}


@pytest.mark.parametrize("action", list(FORMS))
def test_the_author_may_correct_and_void(client, as_user, world, action):
    enc, note = make_note(client, as_user)          # author: Doktor Test
    form = {k: v.format(who="författaren") for k, v in FORMS[action].items()}
    assert act(client, "anteckning", note, action, 1, **form).status_code == 303
    ev = last_target()
    assert (ev.activity, ev.agent_display, ev.target_version) == (ACTIVITY[action],
                                                                 "Doktor Test", 2)


@pytest.mark.parametrize("who", ["doctor2", "nurse"])
@pytest.mark.parametrize("action", list(FORMS))
def test_another_professional_at_the_same_unit_may_not(client, as_user, world, action, who):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)    # even after the author signed
    as_user(doctor2() if who == "doctor2" else nurse())
    n, w = JournalEvent.query.count(), len(world.cdr.writes())
    form = {k: v.format(who="annan") for k, v in FORMS[action].items()}
    _refused(act(client, "anteckning", note, action, 1, **form), 403, "not_author",
             "Bara författaren eller en administratör (SU) kan rätta eller makulera posten.")
    _no_side_effects(world, n, w)


def test_the_signer_is_not_the_author(client, as_user, world):
    enc, note = make_note(client, as_user)
    as_user(doctor2())
    act(client, "anteckning", note, "signera", 1)
    _refused(act(client, "anteckning", note, "ratta", 1, text="x", reason="y"), 403,
             "not_author", "Bara författaren")


@pytest.mark.parametrize("action", list(FORMS))
def test_su_may_correct_and_void_with_the_second_factor(client, as_user, world, action):
    enc, note = make_note(client, as_user)
    as_user(SU2F)
    eps_calls = len(world.eps.calls)
    form = {k: v.format(who="SU") for k, v in FORMS[action].items()}
    assert act(client, "anteckning", note, action, 1, **form).status_code == 303
    ev = last_target()
    assert (ev.activity, ev.agent_role, ev.agent_display, ev.unit_guid) == (
        ACTIVITY[action], "su_admin", "SU Test", None)
    assert ev.second_factor_method == "passkey"
    assert len(world.eps.calls) == eps_calls        # SU skips eps care-access-check
    put = world.cdr.writes()[-1]
    assert put[0] == "PUT"
    # cdr gets the post's unit (Rule 24), not an empty one, and the SU's role
    assert put[2]["X-Patient-Org-Guid"] == UNIT_A and put[2]["X-Operator-User-Role"] == "su_admin"
    p = ev.to_fhir()
    _assert_journal_signering(p)
    assert p["agent"][0]["role"] == [{"text": "systemadministratör"}]
    assert "onBehalfOf" not in p["agent"][0]
    html = page(client)
    assert "systemadministratör, ingen vårdenhet" in html


@pytest.mark.parametrize("sf", [None, {"enrolled": True, "verified": False}])
def test_su_without_the_second_factor_is_refused(client, as_user, world, sf):
    enc, note = make_note(client, as_user)
    blob = dict(SU) if sf is None else dict(SU, second_factor=sf)
    as_user(blob)
    n, w = JournalEvent.query.count(), len(world.cdr.writes())
    _refused(act(client, "anteckning", note, "makulera", 1, reason="r"), 403,
             "second_factor", "andra faktor")
    _no_side_effects(world, n, w)


def test_su_still_cannot_create_sign_or_countersign(client, as_user, world):
    enc, note = make_note(client, as_user)
    act(client, "anteckning", note, "signera", 1)
    as_user(SU2F)
    _refused(new_encounter(client), 403, "role", "inte skapa eller signera")
    _refused(new_note(client, enc), 403, "role", "inte skapa eller signera")
    _refused(act(client, "anteckning", note, "signera", 1), 403, "role", "inte skapa")
    _refused(act(client, "anteckning", note, "kontrasignera", 1), 403, "role", "inte skapa")


def test_correct_and_void_forms_are_shown_only_to_the_author_and_su(client, as_user, world):
    enc, note = make_note(client, as_user)
    ratta = f"/{PATIENT}/anteckning/{note}/ratta"
    assert ratta in page(client)                     # author
    as_user(doctor2())
    html = page(client)
    assert ratta not in html and f"/{PATIENT}/anteckning/{note}/signera" in html
    as_user(SU2F)
    html = page(client)
    assert ratta in html and f"/{PATIENT}/anteckning/{note}/signera" not in html
