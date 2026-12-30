"""#1067: the start page is the doctor's patient list — alphabetical, light
yellow when something waits on the doctor (operator 2026-12-02).

Every page test goes through the real routes with AUTH_MODE=sso (request
loader, care-delivery gate, audit decorator). The ONLY thing patched is the
outbound HTTP boundary (`requests.get` / `requests.post`): one fake answers
as sso (`/api/auth/me/service`), as eps (the unit rosters and
`care-access-check`) and as cdr1 (`/api/v1/clinical/patients`). The journal
rows the markers read are written straight into dashboard's own tables.

Synthetic data only; no personnummer anywhere here.
"""
from __future__ import annotations

import time

import json
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
import sqlalchemy

from app import create_app
from app.models import db

SSO = "https://sso.test"
EPS = "https://eps.test"
CDR = "https://cdr1.test"
TOKEN = "tok-1067"
ME = "dddddddd-1067-4000-8000-0000000000f1"
OTHER = "dddddddd-1067-4000-8000-0000000000f2"
UNIT = "cccccccc-1067-4000-8000-0000000000a1"
UNIT_X = "cccccccc-1067-4000-8000-0000000000b1"      # not mine
P_ADAM = "aaaaaaaa-1067-4000-8000-000000000001"     # Adamsson, Bo
P_ADAM2 = "aaaaaaaa-1067-4000-8000-000000000002"    # Adamsson, Anna
P_OST = "aaaaaaaa-1067-4000-8000-000000000003"      # Östberg
P_AAS = "aaaaaaaa-1067-4000-8000-000000000004"      # Åström
P_ZED = "aaaaaaaa-1067-4000-8000-000000000005"      # zetterlund (lower case)
P_NONAME_B = "aaaaaaaa-1067-4000-8000-0000000000bb"  # cdr1 only
P_NONAME_A = "aaaaaaaa-1067-4000-8000-0000000000aa"  # cdr1 only


def _blob(role="doctor", su=False, units=(UNIT,)):
    return {"user_guid": ME, "email": "lakare@example.test", "display_name": "Doktor Test",
            "user_type": "professional", "is_su_admin": su, "session_phases": [],
            "affiliations": [{"affiliation_guid": f"a{i}", "role": role,
                              "care_unit_guid": u, "care_unit_name": "Enhet Norr"}
                             for i, u in enumerate(units)]}


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body) if body is not None else ""
        self.headers = {}

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


def _p(guid, given, family):
    return {"guid": guid, "resource_id": guid, "identifier_system": "urn:x",
            "identifier_value": "", "given_name": given, "family_name": family,
            "birth_date": None, "is_active": True}


class Fake:
    def __init__(self):
        self.blob = _blob()
        self.roster = [_p(P_OST, "Olle", "Östberg"), _p(P_ADAM, "Bo", "Adamsson"),
                       _p(P_AAS, "Åsa", "Åström"), _p(P_ZED, "Ziggy", "zetterlund"),
                       _p(P_ADAM2, "Anna", "Adamsson")]
        self.cdr = [{"patient_guid": P_NONAME_B, "observation_count": 9,
                     "last_observed_at": "2026-12-01T08:00:00+00:00"},
                    {"patient_guid": P_ZED, "observation_count": 2,
                     "last_observed_at": "2026-11-30T08:00:00+00:00"},
                    {"patient_guid": P_NONAME_A, "observation_count": 1,
                     "last_observed_at": "2026-11-01T08:00:00+00:00"}]
        self.blocked = set()      # patient guids whose check eps refuses (spärr)
        self.check_down = False   # care-access-check unreachable
        self.checks = []

    def get(self, url, headers=None, params=None, timeout=None, **kw):
        headers = dict(headers or {})
        if url == f"{SSO}/api/auth/me/service":
            ok = headers.get("Authorization") == f"Bearer {TOKEN}"
            return _Resp(200, self.blob) if ok else _Resp(401, {"error": "x"})
        if url == f"{SSO}/api/registry/roles":
            return _Resp(200, [{"code": c, "display_name": c, "zone": "care"}
                               for c in ("doctor", "nurse", "other_care")])
        if url == f"{CDR}/api/v1/clinical/patients":
            return _Resp(200, {"patients": self.cdr})
        m = re.fullmatch(rf"{EPS}/api/v1/clinics/([^/]+)/patients", url)
        if m:
            return _Resp(200, self.roster if m.group(1) == UNIT else [])
        return _Resp(404, None)

    def post(self, url, headers=None, json=None, timeout=None, **kw):
        m = re.fullmatch(rf"{EPS}/api/v1/patients/([^/]+)/care-access-check", url)
        if m:
            assert (headers or {}).get("Authorization") == f"Bearer {TOKEN}"
            self.checks.append((m.group(1), json))
            if self.check_down:
                raise requests.ConnectionError("eps down")
            if m.group(1) in self.blocked:
                return _Resp(200, {"allowed": False, "reason": "inre_sparr"})
            return _Resp(200, {"allowed": True, "access_basis": "same_unit"})
        return _Resp(404, None)


@pytest.fixture
def up(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    return fake


def _make_app(active=True):
    app = create_app({
        "TESTING": True, "SECRET_KEY": "test",
        "DATABASE_URL": "sqlite:///:memory:", "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"check_same_thread": False},
                                      "poolclass": sqlalchemy.pool.StaticPool},
        "AUTH_MODE": "sso", "SSO_BASE_URL": SSO, "SSO_CLIENT_ID": "cid",
        "SSO_CLIENT_SECRET": "secret", "SSO_CALLBACK_URL": "https://dashboard.test/cb",
        "IPS_BASE_URL": EPS, "CDR1_BASE_URL": CDR,
        "DASHBOARD_PDHC_SERVICE_KEY": "dashboard-service-key"})
    with app.app_context():
        db.create_all()
        if active:
            from app.journal.models import JournalCutover
            db.session.add(JournalCutover(source_service="record.pdhc", counts={}, digests={}))
            db.session.commit()
    return app


@pytest.fixture
def app():
    a = _make_app()
    with a.app_context():
        yield a
        db.session.remove()


@pytest.fixture
def c(app, up):
    client = app.test_client()
    with client.session_transaction() as s:
        s["sso_token"] = TOKEN
    return client


def _page(c):
    r = c.get("/select")
    assert r.status_code == 200, r.get_data(as_text=True)[:500]
    return r.get_data(as_text=True)


def _rows(html):
    return {m.group(1): m.group(0) for m in
            re.finditer(r'<tr class="prow[^"]*" data-guid="([^"]+)"(.*?)</tr>', html, re.S)}


def _order(html):
    return re.findall(r'<tr class="prow[^"]*" data-guid="([^"]+)"', html)


def _waiting(row):
    return 'data-waiting="ja"' in row and "pk-waiting" in row


# ---------------------------------------------------------------- writers

_T0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def _event(activity, rid, version, *, patient, who=ME, unit=UNIT, rtype="ClinicalImpression",
           kind=None, minutes=0):
    from app.journal.models import JournalEvent
    db.session.add(JournalEvent(
        activity=activity, target_type=rtype, target_id=rid, target_version=version,
        target_ref=f"{rtype}/{rid}/_history/{version}", patient_guid=patient,
        agent_user_guid=who, agent_display="Doktor Test", agent_role="doctor",
        unit_guid=unit, unit_name="Enhet Norr", post_kind=kind,
        reason="skäl" if activity in ("rattad", "makulerad", "felregistrerad") else None,
        second_factor_method=None if activity == "skapad" else "totp",
        recorded_at=_T0 + timedelta(minutes=minutes)))
    db.session.commit()


def _task(patient, *, owner=None, unit=UNIT, status="requested", snapshot=None):
    from app.journal.models import JournalTask
    oid = str(uuid.uuid4())
    db.session.add(JournalTask(
        status=status, focus_id=oid, focus_version=1, focus_ref=f"Observation/{oid}/_history/1",
        observation_status="final", patient_guid=patient, owner_user_guid=owner,
        unit_guid=unit, snapshot=snapshot or {"term": "P-Glukos"}, priority="urgent",
        status_reason="superseded" if status == "cancelled" else None,
        limit_state="pending"))
    db.session.commit()


def _post_to_me(patient, *, sender=OTHER, role="doctor", read=False):
    from app.journal.models import InboxEvent, JournalRecipient
    pid = str(uuid.uuid4())
    ref = f"ClinicalImpression/{pid}/_history/1"
    r = JournalRecipient(patient_guid=patient, post_type="ClinicalImpression", post_id=pid,
                         post_version=1, post_ref=ref, care_unit_guid=UNIT,
                         care_unit_name="Enhet Norr", role=role, sender_user_guid=sender,
                         sender_role="nurse", sender_unit_guid=UNIT,
                         provenance_guid=str(uuid.uuid4()))
    db.session.add(r)
    db.session.commit()
    if read:
        db.session.add(InboxEvent(user_guid=ME, recipient_guid=r.guid, post_ref=ref,
                                  patient_guid=patient, event="read", care_unit_guid=UNIT,
                                  role=role))
        db.session.commit()


# ================================================================ order

def test_alphabetical_family_then_given_swedish_and_no_name_last_by_guid(c, up):
    html = _page(c)
    assert _order(html) == [P_ADAM2, P_ADAM, P_ZED, P_AAS, P_OST, P_NONAME_A, P_NONAME_B]


def test_sort_key_is_family_given_then_nameless_by_guid():
    from app.routes.picker import sort_key
    rows = [{"guid": "b", "family": "", "given": "", "name": ""},
            {"guid": "x", "family": "Ärlig", "given": "A", "name": "A Ärlig"},
            {"guid": "y", "family": "Åberg", "given": "A", "name": "A Åberg"},
            {"guid": "a", "family": "", "given": "", "name": ""},
            {"guid": "z", "family": "berg", "given": "B", "name": "B berg"},
            {"guid": "w", "family": "Berg", "given": "A", "name": "A Berg"}]
    assert [r["guid"] for r in sorted(rows, key=sort_key)] == ["w", "z", "y", "x", "a", "b"]


# ================================================================ markers

def test_nothing_waiting_gives_plain_rows_and_no_banner(c, up):
    html = _page(c)
    assert not any(_waiting(r) for r in _rows(html).values())
    assert "waiting-unknown" not in html and ": ?" not in html
    assert up.checks == []                  # nothing pending -> no eps check at all


def test_an_unsigned_note_i_wrote_is_signeringsbehov(c, up):
    _event("skapad", "n1", 1, patient=P_OST)
    rows = _rows(_page(c))
    assert _waiting(rows[P_OST]) and "signeringsbehov" in rows[P_OST]
    assert not _waiting(rows[P_ADAM])


@pytest.mark.parametrize("case", ["signed", "voided", "other_author", "other_unit",
                                  "corrected_by_other"])
def test_signeringsbehov_is_only_my_unsigned_current_version(c, up, case):
    if case == "signed":
        _event("skapad", "n1", 1, patient=P_OST)
        _event("signerad", "n1", 1, patient=P_OST, minutes=1)
    elif case == "voided":
        _event("skapad", "n1", 1, patient=P_OST)
        _event("makulerad", "n1", 2, patient=P_OST, minutes=1)
    elif case == "other_author":
        _event("skapad", "n1", 1, patient=P_OST, who=OTHER)
    elif case == "other_unit":
        _event("skapad", "n1", 1, patient=P_OST, unit=UNIT_X)
    else:   # someone else made the current version: it is theirs to sign
        _event("skapad", "n1", 1, patient=P_OST)
        _event("signerad", "n1", 1, patient=P_OST, minutes=1)
        _event("rattad", "n1", 2, patient=P_OST, who=OTHER, minutes=2)
    assert not _waiting(_rows(_page(c))[P_OST])


def test_a_correction_i_made_needs_signing_again(c, up):
    _event("skapad", "n1", 1, patient=P_OST)
    _event("signerad", "n1", 1, patient=P_OST, minutes=1)
    _event("rattad", "n1", 2, patient=P_OST, minutes=2)
    assert "signeringsbehov" in _rows(_page(c))[P_OST]


def test_an_unsigned_decision_counts_and_two_posts_say_two(c, up):
    _event("skapad", "d1", 1, patient=P_ADAM, kind="beslut")
    _event("skapad", "e1", 1, patient=P_ADAM, rtype="Encounter")
    assert "2 signeringsbehov" in _rows(_page(c))[P_ADAM]


def test_a_result_to_vidimera_at_my_unit_or_ordered_by_me(c, up):
    _task(P_ADAM)                              # the unit's list (I am läkare there)
    _task(P_OST, owner=ME, unit=UNIT_X)        # I ordered it, another unit
    _task(P_ZED, owner=OTHER, unit=UNIT_X)     # neither: not mine
    _task(P_AAS, status="cancelled")
    rows = _rows(_page(c))
    assert _waiting(rows[P_ADAM]) and "att vidimera" in rows[P_ADAM]
    assert _waiting(rows[P_OST]) and "att vidimera" in rows[P_OST]
    assert not _waiting(rows[P_ZED]) and not _waiting(rows[P_AAS])


def test_a_nurse_is_marked_for_the_units_clinical_notes_only(c, up):
    """T-0014: the marker follows the worklist."""
    up.blob = _blob("nurse")
    note = {"term": "Clinical Note", "note": {"header": "Rubrik", "text": "Text"}}
    _task(P_OST, snapshot=note)
    _task(P_ADAM)
    _task(P_AAS, snapshot=note, unit=UNIT_X)
    rows = _rows(_page(c))
    assert _waiting(rows[P_OST]) and "att vidimera" in rows[P_OST]
    assert not _waiting(rows[P_ADAM]) and not _waiting(rows[P_AAS])


def test_a_nurse_does_not_get_the_units_vidimering_list(c, up):
    up.blob = _blob(role="nurse")
    _task(P_ADAM)
    assert not _waiting(_rows(_page(c))[P_ADAM])


def test_an_unread_inbox_post_is_olasta_meddelanden(c, up):
    _post_to_me(P_AAS)
    _post_to_me(P_ZED, read=True)
    _post_to_me(P_OST, sender=ME)                       # my own post: never mine to read
    _post_to_me(P_ADAM, role="nurse")                   # another address
    rows = _rows(_page(c))
    assert _waiting(rows[P_AAS]) and "olästa meddelanden" in rows[P_AAS]
    for g in (P_ZED, P_OST, P_ADAM):
        assert not _waiting(rows[g])


# ================================================================ spärr

def test_a_marker_behind_a_sparr_is_not_shown_and_not_hinted(c, up):
    _post_to_me(P_AAS)
    _task(P_OST)
    up.blocked = {P_AAS, P_OST}
    html = _page(c)
    rows = _rows(html)
    assert not _waiting(rows[P_AAS]) and not _waiting(rows[P_OST])
    # a refusal is an answer, not an unknown: no "?" that would hint at it
    assert ": ?" not in html and "waiting-unknown" not in html
    assert {g for g, _ in up.checks} == {P_AAS, P_OST}


def test_the_check_is_the_readers_unit_against_the_authors_unit(c, up):
    _post_to_me(P_AAS)
    _page(c)
    (patient, body), = up.checks
    assert patient == P_AAS
    assert body["reader_care_unit_guid"] == UNIT and body["author_clinic_guid"] == UNIT


# ================================================================ unknown is not nothing

def test_eps_check_down_shows_unknown_never_nothing(c, up):
    _post_to_me(P_AAS)
    _task(P_OST)
    up.check_down = True
    html = _page(c)
    rows = _rows(html)
    assert 'id="waiting-unknown"' in html
    assert "svarade inte" in html
    # every unmarked row carries the "?", so it hints at no particular patient
    for g, row in rows.items():
        assert "olästa meddelanden: ?" in row and "att vidimera: ?" in row, g
    assert len(up.checks) == 1              # stopped at the first failure


def test_a_source_that_cannot_be_read_is_unknown(c, up, monkeypatch):
    from app.journal import waiting

    def broken(*a, **k):
        raise sqlalchemy.exc.OperationalError("SELECT", {}, Exception("db gone"))
    monkeypatch.setattr(waiting, "_signing", broken)
    _event("skapad", "n1", 1, patient=P_OST)
    html = _page(c)
    assert 'id="waiting-unknown"' in html and "signeringsbehov (journalen)" in html
    assert "signeringsbehov: ?" in _rows(html)[P_OST]


def test_a_dormant_journal_is_unknown_not_nothing(up):
    a = _make_app(active=False)
    with a.app_context():
        client = a.test_client()
        with client.session_transaction() as s:
            s["sso_token"] = TOKEN
        html = _page(client)
        assert 'id="waiting-unknown"' in html and "record.pdhc" in html
        db.session.remove()


def test_the_check_budget_is_capped(c, up, monkeypatch):
    from app.journal import waiting
    monkeypatch.setattr(waiting, "MAX_SPARR_CHECKS", 2)
    for g in (P_ADAM, P_ADAM2, P_OST, P_AAS):
        _post_to_me(g)
    html = _page(c)
    assert len(up.checks) == 2
    assert 'id="waiting-unknown"' in html and "fler än 2 spärrkontroller" in html


# ================================================================ start page, SU, labels

def test_the_default_start_page_is_the_patient_list_for_a_doctor(c, up):
    r = c.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/select")


def test_a_doctor_may_still_choose_the_inbox_as_start_page(c, up):
    from app.journal.inbox import may_choose_start, wants_inbox_start
    from app.journal.models import UserPreference
    assert may_choose_start(up.blob) and not wants_inbox_start(up.blob)
    db.session.add(UserPreference(user_guid=ME, inbox_start=True))
    db.session.commit()
    r = c.get("/")
    assert r.headers["Location"].endswith("/journal/inkorg")


def test_su_attests_first_and_then_gets_the_break_glass_list_unmarked(c, up):
    up.blob = _blob(su=True, units=())
    _post_to_me(P_AAS)
    html = _page(c)
    assert "Break-glass access" in html and 'class="prow' not in html
    with c.session_transaction() as s:
        s["admin_read_reason"] = "felsökning"
        s["admin_read_reason_expires_at"] = time.time() + 1800  # B-10
    html = _page(c)
    assert set(_rows(html)) == {P_NONAME_B, P_ZED, P_NONAME_A}
    assert 'data-waiting="ja"' not in html and "waiting-unknown" not in html
    assert up.checks == []


def test_the_list_page_labels_say_nothing_about_simulation(c, up):
    html = _page(c).lower()
    body = html[html.index("<main"):] if "<main" in html else html
    for word in ("simul", "synthe", "syntet"):
        assert word not in body


def test_the_yellow_is_a_css_token_and_the_page_does_not_scroll_sideways(c, up):
    _event("skapad", "n1", 1, patient=P_OST)
    html = _page(c)
    assert "--pk-waiting-bg:" in html and "var(--pk-waiting-bg)" in html
    assert re.search(r"@media \(max-width: 700px\)", html)
    assert "pk-col-guid, .pk-col-unit, .pk-col-count { display:none; }" in html


def test_markers_put_no_name_in_the_audit(app, c, up):
    from app.models import DashboardAudit
    _post_to_me(P_AAS)
    _page(c)
    dump = json.dumps([r.payload_snapshot for r in DashboardAudit.query.all()],
                      ensure_ascii=False, default=str)
    assert "Åström" not in dump and '"waiting"' in dump
