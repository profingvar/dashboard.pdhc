"""T-0014: Clinical Note — list, spontaneous creation and vidimering.

Through the real routes; cdr1, eps and request.pdhc are faked at the HTTP
boundary. The blobs are real non-admin ones (AUTH_MODE=sso in the harness), so
the gate is exercised, not bypassed. Synthetic data only.
"""
from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path

import pytest
import requests

from app.journal import cdr as journal_cdr
from app.journal.models import JournalEvent
from app.models import DashboardAudit
from app.services import clinical_note as cn
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    BEARER, KEY, PATIENT, READ_KEY, SU, UNIT_A, UNIT_B, FakeResponse, app, as_user, client,
    csrf, jwho, professional, services)
from app.tests.test_journal_journal_1064 import doctor, nurse
from app.tests.test_journal_vidimering_1064 import (  # noqa: F401 - fixture
    OBS_X, ORDERER, obs, page, rows, sync, task_of, vidimera, w)

URL = f"/dashboard/patients/{PATIENT}/clinical-notes"
PLAN = "ca5e0000-0000-4000-8000-000000000001"
PLAN2 = "ca5e0000-0000-4000-8000-000000000002"
ENDED = "ca5e0000-0000-4000-8000-000000000003"
NOTE = "0b5e0000-0000-4000-8000-0000000000c1"
XSS = "<script>alert('x')</script>"
SECRET = "Hemlig anteckning om patienten"
SECRET_HEADER = "Hemlig rubrik"


def plan(guid, status="active", patient=PATIENT):
    return {"care_plan_guid": guid, "status": status, "patient_guid": patient,
            "period_start": "2026-11-01T00:00:00+00:00",
            "plan_definition_snapshot": {"title": f"Plan {guid[-1]}", "version": "1"}}


def point(oid=NOTE, text="Text", org=UNIT_A, **note):
    return {"code": cn.CANONICAL_CODES[0], "at": "2026-12-01T08:00:00+00:00", "value": None,
            "unit": None, "value_string": text, "org_guid": org, "observation_guid": oid,
            "transaction_guid": None, "ingest_raw_guid": None, "care_plan_guid": PLAN,
            "data_origin": None,
            "clinical_note": {"header": "Rubrik", "origin": "spontaneous",
                              "author": {"type": "Practitioner", "guid": None,
                                         "display": "Doktor Test"},
                              "author_org_guid": org, "care_plan_guid": PLAN, **note}}


class World:
    def __init__(self):
        self.index = [{"patient_guid": PATIENT}]
        self.units = [UNIT_A]
        self.plans = [plan(PLAN), plan(ENDED, "completed")]
        self.points: list = []
        self.details: dict = {}
        self.blocks: list = []
        self.down: set = set()
        self.cdr_status = 201
        self.written: list = []
        self.headers: list = []
        self.reads: list = []

    def get(self, url, headers=None, params=None, timeout=None, allow_redirects=True):
        path = url.split(".test", 1)[1]
        host = url.split("//")[1].split(".")[0]
        if host in self.down or path.rsplit("/", 1)[-1] in self.down:
            raise requests.ConnectionError("down")
        if host == "eps" and path.endswith("/clinics"):
            return FakeResponse(200, [{"care_unit_guid": u, "name": "Enhet"} for u in self.units])
        if host == "eps" and path.endswith("/blocks"):
            return FakeResponse(200, {"blocks": self.blocks})
        if host == "request" and path == "/api/v1/careplans":
            want = dict(params).get("status")
            return FakeResponse(200, {"careplans": [p for p in self.plans
                                                    if not want or p["status"] == want]})
        if path == "/api/v1/clinical/patients":
            return FakeResponse(200, {"patients": self.index})
        if path == f"/api/v1/clinical/patient/{PATIENT}/series":
            self.reads.append((dict(headers), list(params)))
            return FakeResponse(200, {"points": self.points, "next_cursor": None,
                                      "truncated": False})
        m = re.fullmatch(r"/api/v1/clinical/observation/(.+)", path)
        if m:
            return FakeResponse(200, self.details[m.group(1)])
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, json=None, headers=None, timeout=None, allow_redirects=True):
        assert url == "https://cdr.test/api/v1/record/fhir/Observation"
        self.headers.append(dict(headers))
        if self.cdr_status is None:
            raise requests.ConnectionError("down")
        if self.cdr_status >= 400:
            return FakeResponse(self.cdr_status, {"issue": [{"details": {"text": SECRET}}]})
        self.written.append(copy.deepcopy(json))
        return FakeResponse(201, dict(json, meta={"versionId": "1"}))


@pytest.fixture
def world(app, monkeypatch):
    from app.services import ips_client
    x = World()
    monkeypatch.setattr(requests, "get", x.get)
    monkeypatch.setattr(requests, "post", x.post)
    ips_client.invalidate()
    return x


def send(client, **form):
    data = {"csrf_token": csrf(client), "care_plan_guid": PLAN, "text": SECRET,
            "note_header": SECRET_HEADER, **form}
    return client.post(URL, data={k: v for k, v in data.items() if v is not None})


def audits(event=None):
    q = DashboardAudit.query.order_by(DashboardAudit.timestamp.asc())
    return [r for r in q.all() if event is None or r.event_type == event]


# ================================================================ who may write

@pytest.mark.parametrize("role", ["doctor", "nurse", "other_care", "physiotherapist"])
def test_any_professional_who_may_read_the_patient_may_write(client, as_user, world, role):
    as_user(professional(role))
    assert client.get(URL).get_json()["canCreate"] is True
    r = send(client)
    assert r.status_code == 201, r.get_json()
    assert len(world.written) == 1
    assert world.headers[0]["X-Operator-User-Role"] == role


def test_not_logged_in_is_sent_to_login(app, world):
    r = app.test_client().post(URL, data={"text": "x"})
    assert r.status_code == 302 and "login" in r.headers["Location"]
    assert world.written == []


@pytest.mark.parametrize("blob,status", [
    ({"user_guid": "p", "user_type": "patient"}, 403),
    (professional("doctor", affiliations=[]), 403)])
def test_no_care_relationship_is_refused_at_the_door(client, as_user, world, blob, status):
    as_user(blob)
    assert send(client).status_code == status and client.get(URL).status_code == status
    assert world.written == []


def test_another_units_patient_is_refused_and_logged(client, as_user, world):
    as_user(professional("doctor", UNIT_B))
    world.index = [{"patient_guid": "someone-else"}]
    for r in (send(client), client.get(URL)):
        assert r.status_code == 403 and r.get_json()["error"] == "other_organisation"
    assert world.written == []
    assert {a.payload_snapshot["refused"] for a in audits()} == {"other_organisation"}


def analyst():
    """Analysis phase, no care relationship: the secondary-use basis."""
    return professional("researcher", affiliations=[], session_phases=["analysis"])


def test_secondary_use_may_neither_read_nor_write(client, as_user, world):
    as_user(analyst())
    world.points = [point(text=SECRET, header=SECRET_HEADER)]
    r = client.get(URL)
    assert r.status_code == 403 and r.get_json()["error"] == "care_basis_required"
    assert "notes" not in r.get_json() and world.reads == []       # cdr1 never asked
    assert audits()[-1].payload_snapshot["refused"] == "care_basis_required"
    assert audits()[-1].response_status == 403
    r = send(client)
    assert r.status_code == 403 and r.get_json()["error"] == "care_basis_required"
    assert world.written == []


def test_an_su_needs_an_attested_reason_and_it_is_logged(client, as_user, world):
    as_user(SU)
    assert client.get(URL).status_code == 428 and send(client).status_code == 428
    assert world.written == []
    with client.session_transaction() as s:
        s["admin_read_reason"] = "Felsökning"
        s["admin_read_reason_expires_at"] = time.time() + 600
    assert client.get(URL).status_code == 200
    assert world.reads[-1][0]["X-Admin-Read-Reason"] == "Felsökning"
    assert send(client).status_code == 201
    assert audits("clinical_note_attempt")[-1].admin_justification == "Felsökning"
    assert world.headers[-1]["X-Patient-Org-Guid"] == UNIT_A


def test_csrf_is_required(client, world):
    assert send(client, csrf_token="wrong").status_code == 400
    assert send(client, csrf_token=None).status_code == 400
    assert world.written == []


# ================================================================ spärr

def block(clinic):
    return {"guid": "b1", "source_scope_type": "clinic", "source_scope_id": clinic,
            "is_active": True}


def test_sparr_hides_a_blocked_clinics_note_and_refuses_a_note_from_it(client, world):
    world.points = [point(text="SYNLIG", oid=NOTE), point(text="DOLD", org=UNIT_B, oid="o2")]
    world.blocks = [block(UNIT_B)]
    r = client.get(URL)
    assert "SYNLIG" in r.get_data(as_text=True) and "DOLD" not in r.get_data(as_text=True)
    assert r.get_json()["hasBlockedSources"] is True


def test_a_note_from_a_blocked_unit_is_refused(client, world):
    world.blocks = [block(UNIT_A)]
    r = send(client)
    assert r.status_code == 403 and r.get_json()["error"] == "sparr"
    assert world.written == []


def test_unanswered_sparr_fails_closed(client, world):
    world.down = {"blocks"}
    assert send(client).status_code == 503 and client.get(URL).status_code == 503
    assert world.written == []


# ================================================================ what is written

def test_the_observation_is_the_canonical_shape(client, world):
    r = send(client, text="  rad 1\r\nrad 2  ", note_header=" Hembesök ", note_id=NOTE)
    assert r.get_json() == {"observationGuid": NOTE, "version": 1, "carePlanGuid": PLAN}
    b = world.written[0]
    assert (b["resourceType"], b["id"], b["status"]) == ("Observation", NOTE, "final")
    assert b["valueString"] == "rad 1\nrad 2"
    assert b["basedOn"] == [{"reference": f"CarePlan/{PLAN}"}]
    assert b["category"] == [{"coding": [{
        "system": "http://terminology.hl7.org/CodeSystem/observation-category",
        "code": "clinical-note", "display": "Clinical Note"}]}]
    assert b["code"] == {"text": "Hembesök", "coding": [
        {"system": "https://plan.pdhc.se/concepts",
         "code": "00000000-0000-4000-8000-00000000c101", "display": "Clinical Note"},
        {"system": "http://loinc.org", "code": "34109-9", "display": "Note"}]}
    ext = {e["url"]: e for e in b["extension"]}
    assert ext["urn:pdhc:fhir:extension:clinical-note-header"]["valueString"] == "Hembesök"
    assert ext["urn:pdhc:fhir:extension:note-origin"]["valueCode"] == "spontaneous"
    assert b["subject"] == {"reference": f"Patient/{PATIENT}"}
    assert b["performer"][0]["identifier"]["value"] == UNIT_A
    h = world.headers[0]
    assert h["X-Service-Key"] == KEY and h["X-Patient-Org-Guid"] == UNIT_A
    # what is written is what is read back
    d = cn.describe(b)
    assert (d["header"], d["origin"], d["care_plan_guid"], d["author"]["display"],
            d["author_org_guid"]) == ("Hembesök", "spontaneous", PLAN, "Doktor Test", UNIT_A)


def test_the_header_defaults(client, world):
    assert send(client, note_header=None).status_code == 201
    assert world.written[0]["code"]["text"] == "Clinical Note"


@pytest.mark.parametrize("text,ok", [
    ("", False), ("  \r\n\t ", False), (None, False), ("x" * 1024, True), ("x" * 1025, False),
    ("😀" * 1024, True), ("😀" * 1025, False), ("  " + "å" * 1024 + "\n", True),
    ("a\x00b", False)])
def test_text_is_1_to_1024_characters_after_trimming(client, world, text, ok):
    assert send(client, text=text).status_code == (201 if ok else 422)
    assert len(world.written) == ok


@pytest.mark.parametrize("header,ok", [
    ("h", True), ("å" * 120, True), ("h" * 121, False), ("", False), ("   ", False),
    ("a\nb", False)])
def test_header_is_1_to_120_characters(client, world, header, ok):
    assert send(client, note_header=header).status_code == (201 if ok else 422)
    assert len(world.written) == ok


@pytest.mark.parametrize("guid", ["", None, "not-a-guid", ENDED, PLAN2])
def test_only_an_ongoing_care_plan_of_the_patient_is_accepted(client, world, guid):
    r = send(client, care_plan_guid=guid)
    assert r.status_code == 422 and r.get_json()["error"] == "care_plan"
    assert world.written == []


def test_another_patients_plan_is_refused(client, world):
    world.plans.append(plan(PLAN2, patient="0b5c6a1e-6f43-4d6f-9a51-3a2f2b8e0009"))
    assert send(client, care_plan_guid=PLAN2).status_code == 422


@pytest.mark.parametrize("down", ["request", "clinics"])
def test_nothing_is_written_when_the_plan_or_unit_cannot_be_checked(client, world, down):
    world.down = {down}
    assert send(client).status_code == 503 and world.written == []


@pytest.mark.parametrize("cdr_status,status,code", [
    (409, 409, "already_saved"), (403, 502, "cdr_refused"), (422, 502, "cdr_refused"),
    (500, 503, "cdr_unavailable"), (None, 503, "cdr_unavailable")])
def test_cdr1_failures_are_named_and_never_reported_as_saved(client, world, cdr_status,
                                                             status, code):
    world.cdr_status = cdr_status
    r = send(client)
    assert (r.status_code, r.get_json()["error"]) == (status, code)
    assert SECRET not in r.get_data(as_text=True)
    assert audits("clinical_note_create") == []


def test_the_journal_history_reader_still_refuses_observations(app):
    with pytest.raises(ValueError):
        journal_cdr.history("Observation", NOTE, operator="x")
    with pytest.raises(ValueError):
        journal_cdr.create("Condition", {}, operator="x", role="", patient_unit=UNIT_A,
                           session_id=None)


# ================================================================ the audit

@pytest.mark.parametrize("cdr_status", [201, 422])
def test_the_audit_holds_metadata_and_never_text_or_header(client, world, cdr_status):
    world.cdr_status = cdr_status
    send(client, note_id=NOTE)
    send(client, note_header=SECRET_HEADER * 20)
    log = audits()
    outcome = "clinical_note_create" if cdr_status == 201 else "clinical_note_refused"
    assert [a.event_type for a in log[:2]] == ["clinical_note_attempt", outcome]
    meta = log[1].payload_snapshot["clinical_note"]
    assert meta == {"observation": NOTE, "care_plan": PLAN, "origin": "spontaneous",
                    "author_unit": UNIT_A, "patient_unit": UNIT_A,
                    "text_length": len(SECRET), "header_length": len(SECRET_HEADER)}
    assert (log[1].patient_guid, log[1].user_guid) == (PATIENT, professional()["user_guid"])
    everything = json.dumps([[str(getattr(a, c.name)) for c in a.__table__.columns]
                             for a in log])
    assert SECRET not in everything and SECRET_HEADER not in everything


def test_a_write_that_cannot_be_logged_is_not_made(client, world, monkeypatch):
    import app.routes.clinical_notes as routes
    monkeypatch.setattr(routes, "_write_audit_row", lambda **k: False)
    assert send(client).status_code == 503 and world.written == []


# ================================================================ the list

def test_the_list_shows_every_field(client, world):
    world.plans.append(plan(PLAN2))
    world.points = [point(text=XSS + "å" * 900, header=XSS), point(oid="o2", origin="scheduled")]
    r = client.get(URL)
    body = r.get_json()
    assert r.mimetype == "application/json" and r.headers["Cache-Control"] == "no-store"
    n = body["notes"][0]
    assert n["text"] == XSS + "å" * 900 and n["header"] == XSS
    assert (n["author"], n["orgName"], n["carePlanGuid"], n["origin"], n["at"]) == (
        "Doktor Test", "Enhet A", PLAN, "spontaneous", "2026-12-01T08:00:00+00:00")
    assert n["carePlanTitle"] == "Plan 1 (version 1)"
    assert body["notes"][1]["origin"] == "scheduled"
    assert [p["guid"] for p in body["carePlans"]] == [PLAN, PLAN2]      # ongoing only
    asked = [v for k, v in world.reads[0][1] if k == "code"]
    assert asked == list(cn.CANONICAL_CODES)


def test_a_cdr1_without_note_metadata_is_read_from_the_resource(client, world):
    p = point()
    del p["clinical_note"]
    world.points = [p]
    world.details[NOTE] = {"raw_fhir": note()}
    assert client.get(URL).get_json()["notes"][0]["header"] == "Rubrik"


def test_outages_are_named_not_shown_as_empty(client, world):
    world.points = [point()]
    world.down = {"series", "request"}
    b = client.get(URL).get_json()
    assert (b["notesKnown"], b["carePlansKnown"], b["notes"]) == (False, False, [])
    assert b["unavailable"] == ["cdr1:Cdr1Unreachable", "request:RequestUnreachable"]


def test_the_page_has_the_list_and_the_form(client, world):
    html = client.get(f"/dashboard/view/{PATIENT}").get_data(as_text=True)
    panel = html.split('id="panel-notes"', 1)[1].split("</section>", 1)[0]
    assert ">Clinical Note</h2>" in panel and "Add Clinical Note" in panel
    assert 'maxlength="120" required value="Clinical Note"' in panel
    assert "0 / 1024" in panel and 'name="care_plan_guid"' in panel
    assert re.search(r'name="csrf_token" value="[^"]{20,}"', panel)


def test_the_script_never_writes_html():
    js = (Path(__file__).resolve().parents[1] / "static/js/clinical_notes.js").read_text()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "DOMParser"):
        assert sink not in js


# ================================================================ vidimering

def note(oid=NOTE, origin="spontaneous", text="Text", header="Rubrik", version=1,
         status="final"):
    b = cn.build_observation(
        observation_guid=oid, patient_guid=PATIENT, care_plan_guid=PLAN, text=text,
        header=header, author_guid=ORDERER, author_name="Doktor Två", unit_guid=UNIT_A,
        unit_name="Enhet A")
    b["extension"][1]["valueCode"] = origin
    b.update(status=status, meta={"versionId": str(version)})
    return b


def spontaneous(w, res, **kw):
    """A note's feed event as cdr1 makes it: no order and no orderer."""
    w.cdr.add(res, orderer=None, **kw)
    w.cdr.events[-1]["service_request_guid"] = None


def test_a_scheduled_and_a_spontaneous_note_each_get_a_task(client, as_user, w):
    w.cdr.add(note("n-sched", "scheduled", text="Planerad text"))
    spontaneous(w, note("n-spont", text="A" * 1000 + "SLUT", header="Eget initiativ"))
    as_user(doctor())
    html = page(client)
    s, f = task_of("n-sched"), task_of("n-spont")
    assert set(rows(html)) == {s.guid, f.guid}
    assert (s.owner_user_guid, s.unit_guid) == (ORDERER, UNIT_A)
    assert (f.owner_user_guid, f.unit_guid, f.service_request_guid) == (None, UNIT_A, None)
    assert f.snapshot["note"]["care_plan_guid"] == PLAN
    assert "Eget initiativ" in html and "A" * 1000 + "SLUT" in html          # in full
    assert ">Scheduled<" in html and ">Spontaneous<" in html
    assert sync.run().created == 0                                           # once each
    # the Task API's description carries no free text
    assert "Eget initiativ" not in json.dumps(f.to_fhir())
    assert vidimera(client, f).status_code == 303
    assert rows(page(client)) == [s.guid]


def test_note_text_and_header_are_escaped_on_both_vidimering_pages(client, as_user, w):
    spontaneous(w, note(text=XSS, header=XSS))
    as_user(doctor())
    for html in (page(client),
                 client.get(f"/journal/patient/{PATIENT}").get_data(as_text=True)):
        assert XSS not in html
        assert html.count("&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;") == 2


def test_a_patients_own_note_gets_a_task_but_other_patient_data_does_not(client, w):
    spontaneous(w, note(), origin="patient_generated")
    w.cdr.add(obs("0b5e0000-0000-4000-8000-00000000000c", 5.0), origin="patient_generated")
    r = sync.run()
    assert r.created == 1 and r.skipped == {"patient_generated": 1}
    assert task_of(NOTE).snapshot["note"]["text"] == "Text"


def test_a_patient_written_note_reaches_the_units_worklist(client, as_user, w):
    """As gateway sends it: the patient is the author, no orderer. It skips
    cdr1's review queue, so this task is its only clinical check."""
    res = note(text="Skriven av patienten", header="Min fråga")
    res["performer"] = [{"reference": f"Patient/{PATIENT}", "type": "Patient"}]
    res["extension"] = res["extension"][:2]
    spontaneous(w, res, origin="patient_generated")
    as_user(doctor())
    html = page(client)
    t = task_of(NOTE)
    assert rows(html) == [t.guid] and (t.status, t.unit_guid) == ("requested", UNIT_A)
    assert "Min fråga" in html and "Skriven av patienten" in html
    assert vidimera(client, t).status_code == 303 and rows(page(client)) == []


@pytest.mark.parametrize("concept,expected", [
    (cn.CONCEPT_GUID, True), (cn.CONCEPT_GUID.upper(), True), (None, False)])
def test_a_note_is_recognised_by_the_concept_guid_only(concept, expected):
    res = note()
    res["code"]["coding"] = [c for c in res["code"]["coding"] if c["code"] == "34109-9"]
    if concept:
        res["code"]["coding"].append({"system": "urn:pdhc:concept", "code": concept})
    assert cn.is_clinical_note(res) is expected


def test_a_note_without_a_unit_goes_to_the_patients_known_unit(client, w):
    w.cdr.add(obs("0b5e0000-0000-4000-8000-00000000000c", 5.0))
    spontaneous(w, note(), unit=None)
    sync.run()
    assert task_of(NOTE).unit_guid == UNIT_A


def test_a_corrected_note_supersedes_the_open_task(client, w):
    spontaneous(w, note())
    sync.run()
    spontaneous(w, note(text="Rättad", version=2, status="corrected"))
    r = sync.run()
    assert (r.created, r.superseded) == (1, 1)
    assert task_of(NOTE, 2).snapshot["note"]["text"] == "Rättad"


# ================================================================ nurses (Neon review, finding 2)

def patient_written(oid="n-pat"):
    res = note(oid, text="Skriven av patienten")
    res["performer"] = [{"reference": f"Patient/{PATIENT}", "type": "Patient"}]
    res["extension"] = res["extension"][:2]
    return res


def put_note(w, kind):
    if kind == "ordered":
        w.cdr.add(note("n-1", "scheduled"))                      # a doctor ordered it
    elif kind == "spontaneous":
        spontaneous(w, note("n-1"))
    else:
        spontaneous(w, patient_written("n-1"), origin="patient_generated")


def at(role, unit=UNIT_A):
    return {"care_unit_guid": unit, "care_unit_name": "Enhet", "role": role}


@pytest.mark.parametrize("kind", ["ordered", "spontaneous", "patient_written"])
def test_a_nurse_sees_and_vidimerar_the_units_clinical_note(client, as_user, w, kind):
    put_note(w, kind)
    as_user(nurse())
    html = page(client)
    t = task_of("n-1")
    assert rows(html) == [t.guid] and '<button type="submit">Vidimera</button>' in html
    assert t.owner_user_guid == (ORDERER if kind == "ordered" else None)
    assert vidimera(client, t).status_code == 303
    assert task_of("n-1").status == "completed" and rows(page(client)) == []
    ev = JournalEvent.query.one()
    assert (ev.activity, ev.agent_role, ev.agent_user_guid, ev.unit_guid) == (
        "vidimerad", "nurse", nurse()["user_guid"], UNIT_A)


def test_a_nurse_still_neither_sees_nor_vidimerar_the_units_other_results(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    spontaneous(w, note())
    as_user(nurse())
    html = page(client)
    assert rows(html) == [task_of(NOTE).guid] and "läkare vid enheten (D6)" in html
    r = vidimera(client, task_of(OBS_X))
    assert r.status_code == 403 and "(D5)" in r.get_data(as_text=True)
    assert task_of(OBS_X).status == "requested" and JournalEvent.query.count() == 0


def test_the_doctors_list_is_unchanged(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    spontaneous(w, note())
    as_user(doctor())
    html = page(client)
    assert set(rows(html)) == {task_of(NOTE).guid, task_of(OBS_X).guid}
    assert "Som sjuksköterska" not in html


def test_older_results_do_not_push_a_note_out_of_the_nurses_list(client, as_user, w, monkeypatch):
    from app.vidimering import service
    monkeypatch.setattr(service, "MAX_ROWS", 1)
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    spontaneous(w, note())
    as_user(nurse())
    assert rows(page(client)) == [task_of(NOTE).guid]


@pytest.mark.parametrize("affs", [[at("nurse", UNIT_B)], [at("other_care")], [at("researcher")]])
def test_no_one_else_gains_the_units_notes(client, as_user, w, affs):
    spontaneous(w, note())
    sync.run()
    as_user(nurse(affiliations=affs))
    assert rows(page(client)) == []
    assert vidimera(client, task_of(NOTE)).status_code == 403
    assert task_of(NOTE).status == "requested"


def test_the_role_is_read_at_the_tasks_own_unit(client, as_user, w):
    """Nurse at A, doctor at B: A's notes, but not A's other results."""
    w.cdr.add(obs(OBS_X, 12.0))
    spontaneous(w, note())
    as_user(nurse(affiliations=[at("nurse"), at("doctor", UNIT_B)]))
    assert rows(page(client)) == [task_of(NOTE).guid]
    assert vidimera(client, task_of(OBS_X)).status_code == 403
    assert vidimera(client, task_of(NOTE)).status_code == 303


def test_a_nurse_needs_the_second_factor_and_the_sparr_check_too(client, as_user, w):
    spontaneous(w, note())
    sync.run()
    as_user(nurse(second_factor={"enrolled": True, "verified": False}))
    assert vidimera(client, task_of(NOTE)).status_code == 403
    w.eps.answer = {"allowed": False, "zone": 2, "access_basis": None, "reason": "inre_sparr"}
    as_user(nurse())
    assert rows(page(client)) == [] and vidimera(client, task_of(NOTE)).status_code == 403
    assert task_of(NOTE).status == "requested"


# ================================================================ secondary use (finding 4)

EVENTS = f"/dashboard/patients/{PATIENT}/events"
OTHER_CODE = "urn:pdhc:concept/11111111-1111-1111-1111-111111111111"


class NotesForAnyone:
    """A cdr1 client that answers a caller without care units too. The real one
    returns nothing for them today; the gate must not depend on that."""
    base_url = "https://cdr.test"

    def __init__(self, points, detail=None):
        self.points, self.detail = points, detail

    def list_org_patients(self, orgs, **kw):
        return [{"guid": PATIENT}]

    def patient_events(self, guid, orgs, **kw):
        return {"points": copy.deepcopy(self.points), "next_cursor": None, "truncated": False,
                "undated_count": 0}

    def patient_summary(self, guid, orgs, **kw):
        return []

    def observation_detail(self, guid, orgs, **kw):
        return copy.deepcopy(self.detail)


def answer_with(monkeypatch, *points, detail=None):
    from app.services import cdr1_client
    fake = NotesForAnyone(list(points), detail)
    monkeypatch.setattr(cdr1_client, "build_client", lambda: fake)


def plain(oid="o-plain", **kw):
    p = dict(point(oid=oid, text="VANLIGT SVAR"), code=OTHER_CODE, clinical_note=None)
    p.update(kw)
    return p


def without_metadata(p):
    return {k: v for k, v in p.items() if k != "clinical_note"}


def test_the_note_list_refuses_secondary_use_whatever_cdr1_answers(client, as_user, world,
                                                                   monkeypatch):
    answer_with(monkeypatch, point(text=SECRET, header=SECRET_HEADER))
    assert SECRET in client.get(URL).get_data(as_text=True)                  # care: read
    as_user(analyst())
    r = client.get(URL)
    assert r.status_code == 403
    assert SECRET not in r.get_data(as_text=True)
    assert SECRET_HEADER not in r.get_data(as_text=True)


@pytest.mark.parametrize("hidden", [
    point(text=SECRET),
    *[without_metadata(dict(point(text=SECRET), code=c)) for c in cn.CANONICAL_CODES],
    dict(point(text=SECRET), code="something-else"),                # cdr1's metadata decides
    dict(point(text=SECRET), code=cn.CANONICAL_CODES[0].upper(), clinical_note=None)])
@pytest.mark.parametrize("query", ["", f"?code={cn.CANONICAL_CODES[0]}"])
def test_the_event_list_hides_notes_from_secondary_use_only(client, as_user, world, monkeypatch,
                                                            hidden, query):
    answer_with(monkeypatch, plain(), hidden)
    care = client.get(EVENTS + query).get_json()
    assert [r["value"] for r in care["rows"]] == ["VANLIGT SVAR", SECRET]
    as_user(analyst())
    r = client.get(EVENTS + query)
    assert r.status_code == 200
    assert [x["value"] for x in r.get_json()["rows"]] == ["VANLIGT SVAR"]
    assert SECRET not in r.get_data(as_text=True) and NOTE not in r.get_data(as_text=True)
    assert audits()[-1].n_rows_returned == 1


def test_a_general_loinc_note_that_cdr1_says_is_no_clinical_note_stays(client, as_user, world,
                                                                       monkeypatch):
    answer_with(monkeypatch, plain(code="http://loinc.org/34109-9"))
    as_user(analyst())
    assert len(client.get(EVENTS).get_json()["rows"]) == 1


def test_the_event_detail_hides_a_note_from_secondary_use(client, as_user, world, monkeypatch):
    base = {"observation_guid": NOTE, "patient_guid": PATIENT, "at": None, "value": None,
            "unit": None, "org_guid": UNIT_A, "context": {}}
    url = f"/dashboard/events/{NOTE}"
    answer_with(monkeypatch, detail=dict(
        base, code="http://loinc.org/34109-9", value_string=SECRET,
        raw_fhir=note(text=SECRET, header=SECRET_HEADER)))
    assert SECRET in client.get(url).get_data(as_text=True)
    as_user(analyst())
    r = client.get(url)
    assert r.status_code == 404 and r.get_json()["error"] == "not_found"
    assert SECRET not in r.get_data(as_text=True)
    answer_with(monkeypatch, detail=dict(base, code=OTHER_CODE, value_string="VANLIGT SVAR",
                                         raw_fhir={"resourceType": "Observation"}))
    assert client.get(url).status_code == 200
