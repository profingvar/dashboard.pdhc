"""T-0023: signals cdr1 derives from a Clinical Note by machine are never
vidimerad and never shown as results; the note itself still is.

cdr1 is faked at the HTTP boundary. Synthetic data only.
"""
from __future__ import annotations

import pytest
from flask import Flask

import app.routes.nurse as nurse
import app.services.cdr1_client as cdr1_client
from app.journal.models import JournalTask
from app.services import note_extract as ne
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    PATIENT, UNIT_A, FakeResponse, app, as_user, client, jwho, services)
from app.tests.test_clinical_note_t0014 import note, spontaneous
from app.tests.test_journal_vidimering_1064 import (  # noqa: F401 - fixture
    OBS_N, obs, sync, task_of, w)
from app.tests.test_nurse_cross_cdr import CGM_CONCEPT, _fake
from app.tests.test_nurse_sparr import _PID, _app, _obs_entry

C = "00000000-0000-4000-8000-00000000c20"
GUIDS = [f"{C}{n}" for n in range(1, 7)]
TAG = {"system": "urn:pdhc:tag:derived", "code": "note-extract-v1"}
OTHER = "urn:pdhc:concept/11111111-1111-1111-1111-111111111111"
NOTE_CODE = "urn:pdhc:concept/00000000-0000-4000-8000-00000000c101"


def derived(n=1, *, tag=True, version=1, status="final", patient=PATIENT):
    """As in the T-0023 contract: c201..c204 boolean, c205..c206 coded."""
    value = ({"valueBoolean": n % 2 == 1} if n < 5 else {"valueCodeableConcept": {
        "coding": [{"system": "urn:x", "code": "short" if n == 5 else "scheduled"}]}})
    return {"resourceType": "Observation", "id": f"derived-{n}", "status": status,
            "meta": {"versionId": str(version), **({"tag": [TAG]} if tag else {})},
            "subject": {"reference": f"Patient/{patient}"},
            "code": {"coding": [{"system": "https://plan.pdhc.se/concepts",
                                 "code": f"{C}{n}"}]},
            "effectiveDateTime": "2026-12-30T08:00:00+00:00",
            "derivedFrom": [{"reference": "Observation/0b5e0000-0000-4000-8000-0000000000c1"}],
            **value}


def feed(w, res, source="gateway.pdhc"):
    w.cdr.add(res, orderer=None)
    w.cdr.events[-1]["source"] = source


# ================================================================ vidimering

def test_the_constants_are_the_contract():
    assert ne.SOURCE == "cdr.pdhc/note_extract"
    assert {"system": ne.TAG_SYSTEM, "code": ne.TAG_CODE} == TAG
    assert ne.CONCEPT_GUIDS == set(GUIDS)


@pytest.mark.parametrize("source,tag", [
    (ne.SOURCE, True), (ne.SOURCE, False), (None, True)])
def test_derived_signals_get_no_task_and_the_cursor_advances(client, w, source, tag):
    for n in range(1, 7):
        feed(w, derived(n, tag=tag), source)
    out = sync.run()
    assert out.error is None
    assert (out.seen, out.created, out.skipped) == (6, 0, {"derived_analytics": 6})
    assert JournalTask.query.count() == 0
    assert out.cursor_to == sync.cursor().seq == 6
    assert sync.run().seen == 0


def spoofed(oid=OBS_N, meta_source=None):
    """An ordinary result whose sender put the derived tag on it."""
    res = obs(oid, 5.0)
    res["meta"]["tag"] = [TAG]
    if meta_source:
        res["meta"]["source"] = meta_source
    return res


@pytest.mark.parametrize("source", ["gateway.pdhc", "", None])
def test_a_spoofed_tag_does_not_hide_an_ordinary_result_from_vidimering(client, w, source):
    feed(w, spoofed(), source)
    out = sync.run()
    assert (out.seen, out.created, out.skipped) == (1, 1, {})
    assert task_of(OBS_N).status == "requested"


def test_another_source_on_the_event_outranks_everything_in_the_resource(client, w):
    res = derived(1)
    res["meta"]["source"] = f"{ne.SOURCE}|x"
    feed(w, res, "gateway.pdhc")
    assert sync.run().created == 1


@pytest.mark.parametrize("meta_source,skipped", [
    (f"{ne.SOURCE}|run-1", True), (f"{ne.SOURCE}-other|run-1", False),
    ("gateway.pdhc|r-1", False), (["x"], False)])
def test_without_an_event_source_the_resource_meta_source_decides(
        client, w, meta_source, skipped):
    feed(w, spoofed(meta_source=meta_source), None)
    out = sync.run()
    assert (out.created, out.skipped) == (
        (0, {"derived_analytics": 1}) if skipped else (1, {}))


def test_without_any_source_the_concept_alone_does_not_skip(client, w):
    feed(w, derived(1, tag=False), None)
    assert sync.run().created == 1


@pytest.mark.parametrize("status", ["corrected", "entered-in-error", "preliminary"])
def test_a_later_version_of_a_derived_signal_is_skipped_too(client, w, status):
    feed(w, derived(1), ne.SOURCE)
    feed(w, derived(1, version=2, status=status), ne.SOURCE)
    assert sync.run().skipped == {"derived_analytics": 2}
    assert JournalTask.query.count() == 0


def test_the_note_and_an_ordinary_result_still_get_their_tasks(client, w):
    spontaneous(w, note("n-1"))
    for n in range(1, 7):
        feed(w, derived(n), ne.SOURCE)
    w.cdr.add(obs(OBS_N, 5.0))
    out = sync.run()
    assert (out.seen, out.created, out.skipped) == (8, 2, {"derived_analytics": 6})
    assert {t.focus_id for t in JournalTask.query.all()} == {"n-1", OBS_N}
    assert task_of("n-1").snapshot["note"]["text"] == "Text"
    assert sync.cursor().seq == 8


@pytest.mark.parametrize("tags", [
    [{"system": "urn:other", "code": "note-extract-v1"}],
    [{"system": "urn:pdhc:tag:derived", "code": "something-else"}], "x", [None], None])
def test_another_tag_does_not_hide_a_result(client, w, tags):
    res = obs(OBS_N, 5.0)
    res["meta"]["tag"] = tags
    w.cdr.add(res)
    assert sync.run().created == 1


@pytest.mark.parametrize("origin", [None, "patient_generated"])
def test_a_clinical_note_cannot_be_hidden_by_the_tag(client, w, origin):
    """The sender of a note chooses its tags; cdr1 sets `source`."""
    res = note("n-1")
    res["meta"]["tag"] = [TAG]
    spontaneous(w, res, origin=origin)
    assert sync.run().created == 1


# ================================================================ the care views

def point(code, oid="o-1"):
    return {"code": code, "at": "2026-12-30T08:00:00+00:00", "value": None, "unit": None,
            "value_string": None, "value_code": "short", "org_guid": UNIT_A,
            "observation_guid": oid, "transaction_guid": None, "ingest_raw_guid": None,
            "care_plan_guid": None, "data_origin": None, "clinical_note": None}


@pytest.fixture
def cdr1(monkeypatch):
    """The real client; `answers` is what cdr1 says per last path segment."""
    answers = {}

    def get(url, **kw):
        return FakeResponse(200, answers[url.split("/clinical/")[1].split("/")[-1]])
    monkeypatch.setattr(cdr1_client.requests, "get", get)
    with Flask(__name__).test_request_context("/"):
        yield cdr1_client.Cdr1Client(base_url="https://cdr.test"), answers


CODES = [f"{p}/{g}" for g in GUIDS
         for p in ("urn:pdhc:concept", "https://plan.pdhc.se/concepts")] + [
    f"urn:pdhc:concept/{GUIDS[0].upper()}"]


def test_every_cdr1_list_read_leaves_derived_signals_out(cdr1):
    c, answers = cdr1
    codes = [OTHER, *CODES, NOTE_CODE]
    answers["series"] = {"points": [point(x, f"o-{i}") for i, x in enumerate(codes)],
                         "next_cursor": "CUR", "truncated": True, "limit": 100,
                         "undated_count": 0}
    answers["summary"] = {"parameters": [{"code": x, "count": 1} for x in codes]}
    page = c.patient_events(PATIENT, [UNIT_A])
    assert (page["next_cursor"], page["truncated"]) == ("CUR", True)      # paging untouched
    for got in (page["points"], c.patient_series(PATIENT, None, None, None, [UNIT_A]),
                c.patient_summary(PATIENT, [UNIT_A]), c.patient_concepts(PATIENT, [UNIT_A])):
        assert [p["code"] for p in got] == [OTHER, NOTE_CODE]


@pytest.mark.parametrize("detail,shown", [
    ({"code": CODES[0], "raw_fhir": None}, False),
    ({"code": OTHER, "raw_fhir": derived(1)}, False),
    ({"code": OTHER, "raw_fhir": spoofed(meta_source=f"{ne.SOURCE}|run-1")}, False),
    ({"code": OTHER, "raw_fhir": spoofed(meta_source="gateway.pdhc|r-1")}, True),
    ({"code": OTHER, "raw_fhir": spoofed()}, True),
    ({"code": OTHER, "raw_fhir": {"resourceType": "Observation"}}, True),
    ({"code": NOTE_CODE, "raw_fhir": note()}, True)])
def test_the_detail_of_a_derived_signal_is_not_found(cdr1, detail, shown):
    c, answers = cdr1
    answers["o-1"] = detail
    assert (c.observation_detail("o-1", [UNIT_A]) is not None) is shown


def test_the_nurse_summary_leaves_derived_signals_out_also_as_copied_to_cdr2(monkeypatch):
    monkeypatch.setattr(nurse, "get_active_blocks", lambda g, **kw: [])
    monkeypatch.setattr(nurse, "fanout", _fake({"cdr1"}, {
        "cdr1": [{"resource": derived(1)}, _obs_entry(concept=CGM_CONCEPT, value=7.1)],
        "cdr2": [{"resource": derived(5, tag=False)}]}))
    body = _app().test_client().get(f"/api/nurse/patient/{_PID}").get_json()
    assert [v["value"] for v in body["latest_values"]] == [7.1]
    assert body["observation_cdrs"] == ["cdr1"]


def test_the_nurse_summary_shows_an_ordinary_result_with_a_spoofed_tag(monkeypatch):
    entry = _obs_entry(concept=CGM_CONCEPT, value=7.1)
    entry["resource"]["meta"] = {"tag": [TAG], "source": "gateway.pdhc|r-1"}
    monkeypatch.setattr(nurse, "get_active_blocks", lambda g, **kw: [])
    monkeypatch.setattr(nurse, "fanout", _fake({"cdr1"}, {"cdr1": [entry]}))
    body = _app().test_client().get(f"/api/nurse/patient/{_PID}").get_json()
    assert [v["value"] for v in body["latest_values"]] == [7.1]
