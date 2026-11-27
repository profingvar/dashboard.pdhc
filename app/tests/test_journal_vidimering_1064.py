"""Stage 4 (#1056): vidimering — through the real routes.

cdr1 (change feed + vread), dashboard (the limit verdict) and eps (patient
gate, care-access-check, unit rosters) are faked at the HTTP boundary
(`requests.get/post`); no client of record's is patched.

Done-criterion of plan §7 stage 4: an abnormal synthetic result is listed
FIRST, is vidimerad and disappears; a corrected version of it creates a NEW
task. The task guard holds in the DATABASE (SQLite triggers here, Postgres in
test_journal_postgres.py).

Synthetic data only; the worklist never shows a personnummer.
"""
from __future__ import annotations

import copy
import re
import uuid

import pytest
import requests
from sqlalchemy import text

from app.journal.models import JournalEvent, JournalTask, VidimeringCursor, db
from app.vidimering import limits, sync
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    BEARER, KEY, PATIENT, READ_KEY, RECORD_KEY, SU, UNIT_A, UNIT_B, FakeResponse, app,
    as_user, audit_rows, client, csrf, dormant_app, dormant_client, professional,
    services, jwho)
from app.tests.test_journal_journal_1064 import KEY, SF_OK, FakeEps, doctor, doctor2, nurse

#: a SYNTHETIC identifier from the roster — not a personnummer; the worklist
#: must not show identifier_value at all.
SYNTH_ID = "SYNTETISKT-ID-0001"
ORDERER = "44444444-4444-4444-8444-444444444444"        # doctor2() — the orderer
OBS_N = "0b5e0000-0000-4000-8000-00000000000a"           # a normal result
OBS_X = "0b5e0000-0000-4000-8000-00000000000b"           # an abnormal result
PATIENT2 = "0b5c6a1e-6f43-4d6f-9a51-3a2f2b8e0002"


def obs(oid, value, status="final", version=1, orderer=ORDERER, patient=PATIENT,
        term="P-Glukos"):
    r = {"resourceType": "Observation", "id": oid, "status": status,
         "meta": {"versionId": str(version)},
         "subject": {"reference": f"Patient/{patient}"}, "code": {"text": term},
         "effectiveDateTime": "2026-11-25T07:30:00+00:00",
         "valueQuantity": {"value": value, "unit": "mmol/L"}}
    if orderer:
        r["extension"] = [{"url": "urn:pdhc:fhir:extension:requester",
                           "valueReference": {"reference": f"Practitioner/{orderer}",
                                              "type": "Practitioner",
                                              "display": "Doktor Två"}}]
    return r


class FakeCdrFeed:
    """cdr1's change feed and vread, as record's read-only key sees them."""

    def __init__(self):
        self.events: list = []
        self.versions: dict = {}
        self.down = False
        self.calls: list = []

    def add(self, resource, *, unit=UNIT_A, orderer=ORDERER, event="create",
            origin=None, feed_orderer=True):
        v = int(resource["meta"]["versionId"])
        self.versions[(resource["id"], v)] = copy.deepcopy(resource)
        self.events.append({
            "seq": len(self.events) + 1, "event_type": event if v == 1 else "update",
            "resource_type": "Observation", "resource_guid": resource["id"],
            "patient_guid": resource["subject"]["reference"].split("/")[1],
            "org_guid": "cccccccc-perf-4000-8000-000000000000", "version_id": v,
            "status": resource["status"], "patient_org_guid": unit,
            "requester_user_guid": orderer if feed_orderer else None,
            "service_request_guid": "5e000000-0000-4000-8000-000000000001",
            "data_origin": origin, "source": "gateway.pdhc"})

    def __call__(self, url, headers, params):
        h = dict(headers or {})
        path = url.split("cdr.test", 1)[1]
        self.calls.append((path, h, dict(params or {})))
        if self.down:
            raise requests.ConnectionError("cdr down")
        if h.get("X-Source-Service") != "dashboard.pdhc" or h.get("X-Service-Key") != READ_KEY:
            return FakeResponse(403, {"error": "bad key"})
        if path == "/api/v1/fhir/events":
            since, n = int(params["since"]), int(params["_count"])
            assert params["resource_type"] == "Observation"
            evs = [e for e in self.events if e["seq"] > since][:n]
            return FakeResponse(200, {"events": evs, "count": len(evs),
                                      "next_since": evs[-1]["seq"] if evs else since})
        m = re.fullmatch(r"/api/v1/fhir/Observation/([^/]+)/_history/(\d+)", path)
        if m:
            res = self.versions.get((m.group(1), int(m.group(2))))
            return FakeResponse(200, res) if res else FakeResponse(404, {"issue": []})
        raise AssertionError(f"unexpected cdr GET {path}")


class FakeDashboard:
    """The in-process limit verdict (app/dashboard/limit_verdict.observation_limit),
    faked at that function — in record.pdhc this was an HTTP door. It records
    WHO asked (g.access_blob), so a test can see it runs as the person."""

    def __init__(self, cdr):
        self.cdr = cdr
        self.down = False
        self.calls: list = []
        self.range = (3.0, 10.0)

    def __call__(self, oid):
        from flask import g

        from app.dashboard.limit_verdict import LimitAnswer
        self.calls.append((oid, (getattr(g, "access_blob", None) or {}).get("user_guid")))
        if self.down:
            raise requests.ConnectionError("cdr1 down")
        latest = max(v for (o, v) in self.cdr.versions if o == oid)
        res = self.cdr.versions[(oid, latest)]
        value = res["valueQuantity"]["value"]
        lo, hi = self.range
        st = "above" if value > hi else "below" if value < lo else "inside"
        return LimitAnswer(200, {
            "observation_guid": oid, "version": latest, "status": res["status"],
            "value": value, "unit": "mmol/L",
            "limit": {"status": st, "low": lo, "high": hi, "unit": "mmol/L",
                      "sourceKind": "care_plan_goal", "carePlanGuid": "cp-1",
                      "planDefinitionName": "Diabetes typ 2", "limitKind": "action",
                      "comparedValue": value, "reason": None}})


class Roster:
    def __init__(self):
        self.down = False
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append(url)
        if self.down:
            return FakeResponse(503, {"error": "x"})
        unit = url.split("/clinics/")[1].split("/")[0]
        rows = [{"guid": PATIENT, "given_name": "Tolvan", "family_name": "Tolvansson",
                 "identifier_value": SYNTH_ID}] if unit == UNIT_A else []
        return FakeResponse(200, rows)


@pytest.fixture
def w(app, services, monkeypatch):
    cdr, eps, roster = FakeCdrFeed(), FakeEps(), Roster()
    dash = FakeDashboard(cdr)

    def get(url, headers=None, params=None, timeout=None, allow_redirects=True):
        if url.startswith("https://cdr.test/api/v1/fhir/"):
            return cdr(url, headers, params)
        if re.fullmatch(r"https://eps\.test/api/v1/clinics/[^/]+/patients", url):
            return roster(url, headers)
        return services(url, headers=headers, params=params, timeout=timeout,
                        allow_redirects=allow_redirects)

    def post(url, json=None, headers=None, timeout=None, allow_redirects=True):
        if url.startswith("https://eps.test/") and url.endswith("/care-access-check"):
            return eps(url, headers, json)
        raise AssertionError(f"unexpected POST {url}")

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    import app.dashboard.limit_verdict as limit_verdict
    monkeypatch.setattr(limit_verdict, "observation_limit", dash)
    sync.initialise("from_start")

    class W:
        pass
    x = W()
    x.app, x.cdr, x.eps, x.dash, x.roster, x.services = app, cdr, eps, dash, roster, services
    return x


def page(client, flik="enhet") -> str:
    r = client.get(f"/journal/vidimering?flik={flik}")
    assert r.status_code == 200, r.get_data(as_text=True)
    return re.sub(r"\s+", " ", r.get_data(as_text=True))


def rows(html: str) -> list[str]:
    return re.findall(r'<tr class="[^"]*" id="task-([0-9a-f-]+)"', html)


def task_of(oid, version=1) -> JournalTask:
    db.session.expire_all()
    return JournalTask.query.filter_by(focus_ref=f"Observation/{oid}/_history/{version}").one()


def vidimera(client, task: JournalTask, **form):
    tok = csrf(client)
    return client.post(f"/journal/patient/{task.patient_guid}/vidimering/{task.guid}",
                       data={"csrf_token": tok, "flik": "enhet", **form})


# ================================================================ the done-criterion

def test_abnormal_first_vidimerad_disappears_and_a_correction_makes_a_new_task(
        client, as_user, w):
    w.cdr.add(obs(OBS_N, 6.0))           # older, normal
    w.cdr.add(obs(OBS_X, 12.4))          # newer, ABNORMAL
    as_user(doctor())                    # a doctor on the unit (not the orderer)
    html = page(client)
    n, x = task_of(OBS_N), task_of(OBS_X)
    assert rows(html) == [x.guid, n.guid]                 # abnormal FIRST, though newer
    assert "Avvikande" in html and "över gränsen" in html
    assert "gräns 3–10 mmol/L (vårdplanens mål, Diabetes typ 2)" in html
    assert "Tolvan Tolvansson" in html and "12,4 mmol/L" in html
    assert SYNTH_ID not in html
    assert (x.priority, x.limit_state, n.priority) == ("urgent", "judged", "routine")
    assert x.limit_basis["status"] == "above" and x.limit_basis["value"] == 12.4

    r = vidimera(client, x)
    assert r.status_code == 303, r.get_data(as_text=True)
    assert rows(page(client)) == [n.guid]                 # ... and it is gone

    x = task_of(OBS_X)
    ev = db.session.get(JournalEvent, x.vidimering_event_guid)
    assert (x.status, x.completed_by_user_guid) == ("completed", doctor()["user_guid"])
    assert (ev.activity, ev.target_ref, ev.based_on_task_guid, ev.second_factor_method) == (
        "vidimerad", f"Observation/{OBS_X}/_history/1", x.guid, "passkey")
    p = ev.to_fhir()
    assert p["agent"][0]["type"]["coding"][0]["code"] == "verifier"
    assert p["basedOn"] == [{"reference": f"Task/{x.guid}"}]
    assert p["target"] == [{"reference": f"Observation/{OBS_X}/_history/1"}]
    # the patient's journal page shows the vidimering on that result
    jp = re.sub(r"\s+", " ", client.get(f"/journal/patient/{PATIENT}").get_data(as_text=True))
    assert f"Observation/{OBS_X}/_history/1" in jp and "Vidimerad" in jp and "Doktor Test" in jp

    # the lab corrects the result -> version 2 -> a NEW task
    w.cdr.add(obs(OBS_X, 13.1, status="corrected", version=2))
    html = page(client)
    x2 = task_of(OBS_X, 2)
    assert rows(html) == [x2.guid, n.guid]
    assert "korrigerat svar" in html
    assert task_of(OBS_X, 1).status == "completed"        # the old one is untouched
    assert JournalTask.query.filter_by(focus_id=OBS_X).count() == 2


# ================================================================ the sync

def test_sync_is_idempotent_even_from_the_start_again(client, as_user, w):
    w.cdr.add(obs(OBS_N, 6.0))
    w.cdr.add(obs(OBS_X, 12.0))
    assert sync.run().created == 2
    assert sync.run().created == 0                         # nothing new
    db.session.execute(text("UPDATE vidimering_cursor SET seq = 0"))
    db.session.commit()
    again = sync.run()
    assert again.created == 0 and again.skipped == {"task_exists": 2}
    assert JournalTask.query.count() == 2


def test_owner_is_the_orderer_and_the_unit_is_the_patients_not_the_performer(client, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    t = task_of(OBS_X)
    assert (t.owner_user_guid, t.owner_display, t.unit_guid) == (ORDERER, "Doktor Två", UNIT_A)
    assert t.snapshot == {"term": "P-Glukos", "value": 12.0, "unit": "mmol/L", "text": None,
                          "effective": "2026-11-25T07:30:00+00:00"}
    assert t.limit_state == "pending" and t.priority == "urgent"     # not judged = first


def test_orderer_falls_back_to_the_resource_extension(client, w):
    w.cdr.add(obs(OBS_X, 12.0), feed_orderer=False)
    sync.run()
    assert task_of(OBS_X).owner_user_guid == ORDERER


def test_a_correction_supersedes_an_open_task_and_keeps_owner_and_unit(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    w.cdr.add(obs(OBS_X, 12.2, status="amended", version=2, orderer=None), unit=None,
              orderer=None)
    r = sync.run()
    assert (r.created, r.superseded) == (1, 1)
    t1, t2 = task_of(OBS_X, 1), task_of(OBS_X, 2)
    assert (t1.status, t1.status_reason, t1.superseded_by_task_guid) == (
        "cancelled", "superseded", t2.guid)
    assert (t2.owner_user_guid, t2.unit_guid) == (ORDERER, UNIT_A)
    as_user(doctor())
    r = vidimera(client, t1)
    assert r.status_code == 409 and "nya versionen" in r.get_data(as_text=True)


def test_entered_in_error_cancels_and_preliminary_and_patient_data_make_nothing(client, w):
    w.cdr.add(obs(OBS_X, 12.0))
    w.cdr.add(obs(OBS_N, 6.0, status="preliminary"))
    w.cdr.add(obs("0b5e0000-0000-4000-8000-00000000000c", 5.0), origin="patient_generated")
    r = sync.run()
    assert r.created == 1
    assert r.skipped == {"status_preliminary": 1, "patient_generated": 1}
    w.cdr.add(obs(OBS_X, 12.0, status="entered-in-error", version=2))
    assert sync.run().cancelled_eie == 1
    t = task_of(OBS_X)
    assert (t.status, t.status_reason) == ("cancelled", "entered_in_error")
    assert JournalTask.query.filter_by(focus_id=OBS_X).count() == 1


def test_a_cdr_failure_stops_where_it_is_and_resumes(client, w):
    w.cdr.add(obs(OBS_X, 12.0))
    w.cdr.down = True
    r = sync.run()
    assert r.error and r.created == 0
    assert db.session.get(VidimeringCursor, "cdr1").seq == 0
    w.cdr.down = False
    assert sync.run().created == 1


def test_an_uninitialised_cursor_is_named_not_read_as_zero(client, as_user, w):
    db.session.execute(text("DELETE FROM vidimering_cursor"))
    db.session.commit()
    w.cdr.add(obs(OBS_X, 12.0))
    as_user(doctor())
    html = page(client)
    assert "Synkningen av nya svar från cdr1 är inte startad" in html
    assert JournalTask.query.count() == 0


def test_cli_init_at_head_skips_history_then_syncs_new_results(app, w):
    db.session.execute(text("DELETE FROM vidimering_cursor"))
    db.session.commit()
    w.cdr.add(obs(OBS_N, 6.0))
    runner = app.test_cli_runner()
    r = runner.invoke(args=["sync-vidimering"])
    assert r.exit_code != 0 and "not initialised" in r.output
    r = runner.invoke(args=["sync-vidimering", "--init-at-head"])
    assert r.exit_code == 0 and "at_head at seq 1" in r.output
    assert JournalTask.query.count() == 0                  # history made no task
    w.cdr.add(obs(OBS_X, 12.0))
    r = runner.invoke(args=["sync-vidimering", "--batch", "50"])
    assert r.exit_code == 0 and "1 tasks" in r.output, r.output
    r = runner.invoke(args=["sync-vidimering", "--from-start"])
    assert r.exit_code != 0 and "already initialised" in r.output


# ================================================================ D6: who sees which list

def test_mina_is_the_orderers_and_enhetens_is_every_doctor_on_the_unit(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    as_user(doctor2())                                     # the orderer
    assert len(rows(page(client, "mina"))) == 1
    as_user(doctor())                                      # a doctor on the unit
    assert rows(page(client, "mina")) == []
    assert len(rows(page(client, "enhet"))) == 1
    as_user(nurse())                                       # a nurse, not the orderer
    html = page(client, "enhet")
    assert rows(html) == [] and "läkare vid enheten" in html
    as_user(doctor(affiliations=[{"care_unit_guid": UNIT_B, "care_unit_name": "Enhet B",
                                  "role": "doctor"}]))
    assert rows(page(client, "enhet")) == []                # another unit's doctor


def test_no_orderer_goes_to_the_units_list(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0, orderer=None), orderer=None)
    as_user(doctor())
    html = page(client, "enhet")
    assert len(rows(html)) == 1 and "enhetens lista (Enhet A)" in html


# ================================================================ D5: who may vidimera

def test_a_nurse_who_is_not_the_orderer_is_refused(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    as_user(nurse())
    r = vidimera(client, task_of(OBS_X))
    assert r.status_code == 403 and "(D5)" in r.get_data(as_text=True)
    assert task_of(OBS_X).status == "requested" and JournalEvent.query.count() == 0


def test_a_nurse_who_ordered_it_may_vidimera(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0, orderer=nurse()["user_guid"]),
              orderer=nurse()["user_guid"])
    as_user(nurse())
    assert len(rows(page(client, "mina"))) == 1
    assert vidimera(client, task_of(OBS_X)).status_code == 303
    assert JournalEvent.query.one().agent_role == "nurse"


def test_a_doctor_elsewhere_cannot_open_the_patient(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    as_user(doctor(affiliations=[{"care_unit_guid": UNIT_B, "care_unit_name": "Enhet B",
                                  "role": "doctor"}]))
    assert vidimera(client, task_of(OBS_X)).status_code == 403
    assert task_of(OBS_X).status == "requested"


def test_an_su_sees_the_list_read_only_and_cannot_vidimera(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    as_user(SU)
    html = page(client, "enhet")
    assert len(rows(html)) == 1 and "kan inte vidimera" in html
    assert "<button type=\"submit\">Vidimera</button>" not in html
    r = vidimera(client, task_of(OBS_X))
    assert r.status_code == 403
    assert task_of(OBS_X).status == "requested"


def test_second_factor_is_required(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    as_user(doctor(second_factor={"enrolled": True, "verified": False}))
    r = vidimera(client, task_of(OBS_X))
    assert r.status_code == 403 and "andra faktor" in r.get_data(as_text=True)
    assert task_of(OBS_X).status == "requested" and JournalEvent.query.count() == 0


def test_twice_is_one_vidimering_and_a_refusal(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    as_user(doctor())
    assert vidimera(client, task_of(OBS_X)).status_code == 303
    as_user(doctor2())
    r = vidimera(client, task_of(OBS_X))
    assert r.status_code == 409 and "redan vidimerat av Doktor Test" in r.get_data(as_text=True)
    assert JournalEvent.query.count() == 1


def test_csrf_is_required(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    as_user(doctor())
    t = task_of(OBS_X)
    r = client.post(f"/journal/patient/{PATIENT}/vidimering/{t.guid}", data={"csrf_token": "bad"})
    assert r.status_code == 400 and task_of(OBS_X).status == "requested"


def test_the_attempt_and_outcome_are_logged(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    as_user(doctor())
    vidimera(client, task_of(OBS_X))
    rows_ = audit_rows(action="vidimering")
    assert sorted(r.outcome for r in rows_) == ["attempt", "served"]


# ================================================================ spärr (eps), fail closed

def test_a_sparr_hides_the_row_and_refuses_the_act(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    w.eps.answer = {"allowed": False, "zone": 2, "access_basis": None, "reason": "inre_sparr"}
    as_user(doctor())
    html = page(client)
    assert rows(html) == [] and "1 svar visas inte" in html and "inre spärr" in html
    r = vidimera(client, task_of(OBS_X))
    assert r.status_code == 403 and task_of(OBS_X).status == "requested"


def test_eps_down_hides_rows_and_refuses_the_act(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    w.eps.status = 503
    as_user(doctor())
    html = page(client)
    assert rows(html) == [] and "fail closed" in html
    r = vidimera(client, task_of(OBS_X))
    assert r.status_code == 503 and task_of(OBS_X).status == "requested"


# ================================================================ D7: the limit, fail safe

def test_dashboard_down_sorts_as_abnormal_never_as_normal(client, as_user, w):
    w.cdr.add(obs(OBS_N, 6.0))                   # older; judged normal while dashboard is up
    as_user(doctor())
    page(client)
    assert task_of(OBS_N).priority == "routine"
    w.dash.down = True
    w.cdr.add(obs(OBS_X, 6.1))                   # newer, normal value, dashboard down
    html = page(client)
    x, n = task_of(OBS_X), task_of(OBS_N)
    assert rows(html) == [x.guid, n.guid]                  # first, though newer
    assert (x.limit_state, x.priority) == ("unavailable", "urgent")
    assert "gränskontroll ej tillgänglig" in html
    w.dash.down = False                                    # asked again next time
    page(client)
    assert task_of(OBS_X).priority == "routine"


def test_the_limit_is_asked_in_process_as_the_professional(client, as_user, w):
    """#1064: no HTTP hop and no service key — the verdict runs under the
    logged-in person, so dashboard's own gate and spärr apply to it."""
    w.cdr.add(obs(OBS_X, 12.0))
    as_user(doctor())
    page(client)
    assert w.dash.calls == [(OBS_X, doctor()["user_guid"])]
    page(client)
    assert len(w.dash.calls) == 1                          # judged once, not re-asked


def test_a_refused_verdict_is_unavailable_not_normal(client, as_user, w, monkeypatch):
    """A non-200 from the verdict (no basis, spärr, cdr1 down) must never
    read as normal: the task stays urgent and is asked again next time."""
    from app.dashboard.limit_verdict import LimitAnswer
    import app.dashboard.limit_verdict as limit_verdict
    monkeypatch.setattr(limit_verdict, "observation_limit",
                        lambda oid: LimitAnswer(404, {"error": "not_found"}))
    w.cdr.add(obs(OBS_X, 6.0))
    as_user(doctor())
    page(client)
    t = task_of(OBS_X)
    assert (t.limit_state, t.priority) == ("unavailable", "urgent")


@pytest.mark.parametrize("answer,state,prio", [
    ({"version": 1, "limit": {"status": "above"}}, "judged", "urgent"),
    ({"version": 1, "limit": {"status": "below"}}, "judged", "urgent"),
    ({"version": 1, "limit": {"status": "inside"}}, "judged", "routine"),
    ({"version": 1, "limit": {"status": "no_limit"}}, "judged", "routine"),
    ({"version": 1, "limit": {"status": "not_numeric"}}, "judged", "routine"),
    ({"version": 1, "limit": {"status": "unknown"}}, "unavailable", "urgent"),
    ({"version": 1, "limit": {"status": "conflict"}}, "unavailable", "urgent"),
    ({"version": 1, "limit": {"status": "unit_mismatch"}}, "unavailable", "urgent"),
    ({"version": 1, "limit": {"status": "invalid_limit"}}, "unavailable", "urgent"),
    ({"version": 2, "limit": {"status": "inside"}}, "unavailable", "urgent"),  # other version
    ({"version": 1, "limit": None}, "unavailable", "urgent"),
    (None, "unavailable", "urgent"),
])
def test_classify_never_turns_a_missing_verdict_into_normal(answer, state, prio):
    o = limits.classify(answer, 1)
    assert (o.limit_state, o.priority) == (state, prio)


# ================================================================ the DATABASE guard

def _closed_task(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    as_user(doctor())
    assert vidimera(client, task_of(OBS_X)).status_code == 303
    return task_of(OBS_X)


@pytest.mark.parametrize("sql", [
    "UPDATE journal_task SET status='requested', completed_at=NULL, "
    "completed_by_user_guid=NULL, vidimering_event_guid=NULL",
    "UPDATE journal_task SET completed_by_display='någon annan'",
    "UPDATE journal_task SET priority='routine'",
    "DELETE FROM journal_task",
])
def test_a_completed_task_cannot_be_changed_or_removed(client, as_user, w, sql):
    _closed_task(client, as_user, w)
    with pytest.raises(Exception, match="guarded"):
        db.session.execute(text(sql))
    db.session.rollback()
    t = task_of(OBS_X)
    assert (t.status, t.completed_by_display) == ("completed", "Doktor Test")


@pytest.mark.parametrize("sql", [
    "UPDATE journal_task SET focus_version=2, focus_ref='Observation/x/_history/2'",
    "UPDATE journal_task SET owner_user_guid='someone-else'",
    "UPDATE journal_task SET patient_guid='p2'",
    "DELETE FROM journal_task",
])
def test_an_open_task_keeps_its_identity(client, w, sql):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    with pytest.raises(Exception, match="guarded"):
        db.session.execute(text(sql))
    db.session.rollback()
    assert task_of(OBS_X).owner_user_guid == ORDERER


def test_an_open_task_takes_its_verdict(client, w):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    db.session.execute(text("UPDATE journal_task SET priority='routine', limit_state='judged'"))
    db.session.commit()
    assert task_of(OBS_X).priority == "routine"


@pytest.mark.parametrize("sql,match", [
    ("UPDATE journal_task SET status='completed'", "ck_jtask_completed"),
    ("UPDATE journal_task SET status='cancelled'", "ck_jtask_cancelled"),
    ("UPDATE journal_task SET status='done'", "ck_jtask_status"),
])
def test_a_status_change_must_carry_its_facts(client, w, sql, match):
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    with pytest.raises(Exception, match=match):
        db.session.execute(text(sql))
    db.session.rollback()


def test_a_vidimering_event_must_name_its_task_and_an_observation(client, w):
    base = dict(guid=str(uuid.uuid4()), activity="vidimerad", target_type="Observation",
                target_id="o1", target_version=1, target_ref="Observation/o1/_history/1",
                patient_guid=PATIENT, agent_user_guid="u1", agent_role="doctor",
                unit_guid=UNIT_A, second_factor_method="passkey", recorded_at=None)
    from sqlalchemy.exc import IntegrityError
    for over in ({"based_on_task_guid": None},
                 {"target_type": "Encounter", "target_ref": "Encounter/o1/_history/1",
                  "based_on_task_guid": "t1"}):
        ev = JournalEvent(**{**base, "guid": str(uuid.uuid4()), **over})
        ev.recorded_at = None
        db.session.add(ev)
        with pytest.raises(IntegrityError, match="ck_jprov_vidimerad"):
            db.session.flush()
        db.session.rollback()


# ================================================================ FHIR, extract, API

def test_task_is_a_journal_vidimering(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    as_user(doctor())
    page(client)
    r = client.get(f"/api/v1/journal/patients/{PATIENT}/tasks")
    assert r.status_code == 200
    (e,) = r.get_json()["entry"]
    t = e["resource"]
    assert t["meta"]["profile"] == [
        "https://record.pdhc.se/fhir/StructureDefinition/journal-vidimering"]
    assert t["code"]["coding"][0] == {"system": "https://record.pdhc.se/fhir/CodeSystem/"
                                                "journal-uppgift", "code": "vidimering",
                                      "display": "Vidimering av svar"}
    assert (t["intent"], t["status"], t["priority"]) == ("order", "requested", "urgent")
    assert t["focus"]["reference"] == f"Observation/{OBS_X}/_history/1"
    assert t["for"]["reference"] == f"Patient/{PATIENT}"
    assert t["owner"]["type"] == "Practitioner" and ORDERER in t["owner"]["identifier"]["value"]
    assert t["authoredOn"].endswith("Z") and t["description"] == "P-Glukos: över gränsen"


def test_the_extract_lists_the_vidimering_and_the_tasks(client, as_user, w):
    _closed_task(client, as_user, w)
    r = client.get(f"/api/v1/patient-extract/{PATIENT}")
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body["schema"] == "pdhc.patient-extract/1" and body["service"] == "dashboard.pdhc"
    ev = next(s for s in body["sections"] if s["key"] == "journal_events")
    (item,) = ev["items"]
    assert item["versions"][0]["summary_sv"].startswith("Vidimerad: svar version 1")
    assert "vidimeringar" in ev["title_sv"]
    tasks = next(s for s in body["sections"] if s["key"] == "vidimering_tasks")
    assert tasks["items"][0]["current_status"] == "completed"
    assert "vidimerad av Doktor Test" in tasks["items"][0]["versions"][0]["summary_sv"]


def test_each_patient_on_the_worklist_is_read_logged(client, as_user, w):
    w.cdr.add(obs(OBS_X, 12.0))
    w.cdr.add(obs(OBS_N, 6.0, patient=PATIENT2))
    as_user(doctor())
    page(client)
    logged = {r.patient_guid for r in audit_rows(action="vidimering_worklist")}
    assert logged == {PATIENT, PATIENT2}


def test_names_come_from_eps_and_an_unknown_one_says_so(client, as_user, w):
    w.cdr.add(obs(OBS_N, 6.0, patient=PATIENT2))
    as_user(doctor())
    html = page(client)
    assert "namn okänt" in html and "Tolvan" not in html
    w.roster.down = True
    w.cdr.add(obs(OBS_X, 12.0))
    assert "kunde inte ge alla namn" in page(client)


def test_the_journal_page_links_the_worklist(client, as_user, w):
    as_user(doctor())
    html = client.get(f"/journal/patient/{PATIENT}").get_data(as_text=True)
    assert 'href="/journal/vidimering"' in html


def test_vidimeringar_api_answers_per_exact_version(client, as_user, w):
    """#1064: what record's EEHRxF exports read (was eehrxf/sources.vidimeringar)."""
    _closed_task(client, as_user, w)
    ref = f"Observation/{OBS_X}/_history/1"
    other = f"Observation/{OBS_X}/_history/2"
    r = client.get(f"/api/v1/journal/patients/{PATIENT}/vidimeringar",
                   query_string=[("ref", ref), ("ref", other)])
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert set(body) == {ref}                       # only the version that was vidimerad
    assert body[ref]["resourceType"] == "Provenance"
    assert body[ref]["activity"]["coding"][0]["code"] == "vidimerad"
    bad = client.get(f"/api/v1/journal/patients/{PATIENT}/vidimeringar",
                     query_string={"ref": "Patient/x"})
    assert bad.status_code == 400 and bad.get_json()["error"] == "bad_ref"
    many = client.get(f"/api/v1/journal/patients/{PATIENT}/vidimeringar",
                      query_string=[("ref", f"Observation/o{i}/_history/1") for i in range(501)])
    assert many.status_code == 400 and many.get_json()["error"] == "too_many_refs"


def test_a_race_gives_one_vidimering_and_a_refusal(client, as_user, w, monkeypatch):
    """Another doctor completes the task between our status check and our
    write: the conditional UPDATE (status still requested) must refuse, and
    our provenance row must roll back with it."""
    from datetime import datetime, timezone

    from app.journal import care_access
    from app.vidimering import service
    w.cdr.add(obs(OBS_X, 12.0))
    sync.run()
    t = task_of(OBS_X)
    real = care_access.check

    def racing_check(*a, **kw):
        db.session.execute(text(
            "UPDATE journal_task SET status='completed', completed_at=:n, "
            "completed_by_user_guid='other', completed_by_display='Doktor Annan', "
            "vidimering_event_guid=:e WHERE guid=:g"),
            {"n": datetime.now(timezone.utc), "e": str(uuid.uuid4()), "g": t.guid})
        db.session.commit()
        return real(*a, **kw)
    monkeypatch.setattr(service.care_access, "check", racing_check)
    as_user(doctor())
    r = vidimera(client, t)
    assert r.status_code == 409, r.get_data(as_text=True)
    assert JournalEvent.query.count() == 0
    assert task_of(OBS_X).completed_by_user_guid == "other"
