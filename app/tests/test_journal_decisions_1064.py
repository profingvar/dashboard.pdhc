"""Stage 5 (#1057): medical decisions — through the real routes.

cdr1, eps, icd11.pdhc and request.pdhc are faked at the HTTP boundary
(`requests.get/post/put`), never by patching record's own clients. FakeCdr
(tests/test_journal.py) behaves like cdr's record door, keeping a body id.

Done-criterion of plan §7 stage 5: the chain beställning -> svar ->
vidimering -> beslut -> ny beställning goes through and is traceable BOTH
ways (test_the_chain_...).

Operator decision 2026-11-25 (RATIFIED): a decision — and the order made from
it — is made by a LÄKARE at the patient's unit or an SU; a sjuksköterska is
refused (test_a_nurse_...), in the service AND in the database.

Synthetic data only.
"""
from __future__ import annotations

import copy
import re
import uuid
from datetime import datetime, timezone

import pytest
import requests
from sqlalchemy import text

from app.journal import decision as decision_mod
from app.journal.models import JournalEvent, JournalTask, db
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    BEARER, KEY, PATIENT, READ_KEY, RECORD_KEY, SU, UNIT_A, UNIT_B, FakeResponse, app,
    as_user, audit_rows, client, csrf, dormant_app, dormant_client, professional,
    services, jwho)
from app.tests.test_journal_journal_1064 import (SF_OK, act, doctor, doctor2, last_target, new_encounter,
                                new_note, nurse, page, world)  # noqa: F401

OBS = "0b5e0000-0000-4000-8000-000000001057"
OBS_OPEN = "0b5e0000-0000-4000-8000-00000000105a"
SR_ORIGIN = "5e000000-0000-4000-8000-000000001057"
PD = "9d000000-0000-4000-8000-000000001057"
SU2F = dict(SU, second_factor=dict(SF_OK), session_id="sid-su")


# ---------------------------------------------------------------- fakes

class FakeIcd11:
    """icd11.pdhc: /validate (preview) and POST /episodes. Checks the bearer
    and that a decision names its encounter, like the real route (#1057)."""

    def __init__(self):
        self.calls: list = []
        self.reject: set = set()
        self.fail_create_on: set = set()
        self.down = False

    def get(self, url, headers, params):
        self.calls.append(("GET", url, dict(headers or {}), dict(params or {})))
        if self.down:
            raise requests.ConnectionError("icd11 down")
        assert headers.get("Authorization") == "Bearer test-bearer"
        code = params["code"]
        if code in self.reject:
            return FakeResponse(422, {"issue": [{"details": {"text": f"{code} does not exist"}}]})
        return FakeResponse(200, {"canonical": code, "label": f"Diagnos {code}"})

    def post(self, url, headers, body):
        self.calls.append(("POST", url, dict(headers or {}), copy.deepcopy(body)))
        assert headers.get("Authorization") == "Bearer test-bearer"
        if body.get("clinical_impression_guid") and not body.get("decision_encounter_guid"):
            return FakeResponse(400, {"issue": [{"details": {"text": "encounter required"}}]})
        if body["code"] in self.fail_create_on:
            return FakeResponse(503, {"issue": [{"details": {"text": "register down"}}]})
        cid = str(uuid.uuid4())
        return FakeResponse(201, {
            "resourceType": "Condition", "id": cid, "meta": {"versionId": "1"},
            "code": {"coding": [{"code": body["code"], "display": f"Diagnos {body['code']}"}],
                     "text": f"Diagnos {body['code']}"}})

    def creates(self):
        return [c for c in self.calls if c[0] == "POST"]


class FakeRequest:
    """request.pdhc: create order (bearer on X-API-Key), the reverse read by
    supporting-info, and the PlanDefinition proxy."""

    def __init__(self):
        self.orders: list = []
        self.calls: list = []
        self.down = False

    def get(self, url, headers, params):
        self.calls.append(("GET", url, dict(headers or {}), dict(params or {})))
        if self.down:
            raise requests.ConnectionError("request down")
        assert headers.get("X-API-Key") == "test-bearer"
        if url.endswith("/api/v1/PlanDefinition"):
            return FakeResponse(200, {"items": [{"guid": PD, "title": "HbA1c-kontroll",
                                                 "version": "1.0"}]})
        m = re.search(r"/api/v1/patients/([^/]+)/ServiceRequest$", url)
        assert m, url
        want = params["supporting-info"]
        items = [o for o in self.orders if o["patient_guid"] == m.group(1) and any(
            r == want or r.startswith(want + "/") for r in o["supporting_info"])]
        return FakeResponse(200, {"items": items, "total": len(items)})

    def post(self, url, headers, body):
        self.calls.append(("POST", url, dict(headers or {}), copy.deepcopy(body)))
        if self.down:
            raise requests.ConnectionError("request down")
        assert url.endswith("/api/v1/ServiceRequest")
        assert headers.get("X-API-Key") == "test-bearer"
        o = {"guid": str(uuid.uuid4()), "status": "draft",
             "patient_guid": body["patient_guid"],
             "supporting_info": list(body.get("supporting_info") or []),
             "encounter_guid": body.get("encounter_guid"),
             "plan_definition_snapshot": {"title": "HbA1c-kontroll"},
             "requester_user_name": "Doktor Test", "created_at": "2026-11-25T12:00:00Z"}
        self.orders.append(o)
        return FakeResponse(201, o)


@pytest.fixture
def dworld(app, world, monkeypatch):
    app.config["ICD11_BASE_URL"] = "https://icd11.test"
    icd, req = FakeIcd11(), FakeRequest()
    prev_get, prev_post = requests.get, requests.post

    def get(url, headers=None, params=None, timeout=None, allow_redirects=True):
        if url.startswith("https://icd11.test/"):
            return icd.get(url, headers, params)
        if url.startswith("https://request.test/api/v1/") and "patient-extract" not in url:
            return req.get(url, headers, params)
        return prev_get(url, headers=headers, params=params, timeout=timeout,
                        allow_redirects=allow_redirects)

    def post(url, json=None, headers=None, timeout=None, allow_redirects=True):
        if url.startswith("https://icd11.test/"):
            return icd.post(url, headers, json)
        if url.startswith("https://request.test/"):
            return req.post(url, headers, json)
        return prev_post(url, json=json, headers=headers, timeout=timeout,
                         allow_redirects=allow_redirects)

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    world.icd, world.req = icd, req
    return world


# ---------------------------------------------------------------- helpers

def task(obs=OBS, version=1, *, completed=True, unit=UNIT_A):
    """A vidimering task on one Observation version; completed = vidimerad by
    doctor2 (the orderer) through a journal_provenance row, the way stage 4
    writes it (the DB guard allows requested -> completed once)."""
    now = datetime.now(timezone.utc)
    t = JournalTask(focus_id=obs, focus_version=version,
                    focus_ref=f"Observation/{obs}/_history/{version}", observation_status="final",
                    patient_guid=PATIENT, owner_user_guid=doctor2()["user_guid"],
                    owner_display="Doktor Två", unit_guid=unit,
                    service_request_guid=SR_ORIGIN, priority="urgent", limit_state="judged",
                    snapshot={"term": "HbA1c", "value": 58.0, "unit": "mmol/mol",
                              "effective": "2026-11-24T08:00:00+00:00"})
    db.session.add(t)
    db.session.commit()
    if completed:
        ev = JournalEvent(activity="vidimerad", target_type="Observation", target_id=obs,
                          target_version=version, target_ref=t.focus_ref, patient_guid=PATIENT,
                          agent_user_guid=doctor2()["user_guid"], agent_display="Doktor Två",
                          agent_role="doctor", unit_guid=unit, second_factor_method="passkey",
                          based_on_task_guid=t.guid, recorded_at=now)
        db.session.add(ev)
        db.session.flush()
        db.session.execute(text("UPDATE journal_task SET status='completed', completed_at=:n, "
                                "completed_by_user_guid=:u, completed_by_display='Doktor Två', "
                                "vidimering_event_guid=:e WHERE guid=:g"),
                           {"n": now, "u": doctor2()["user_guid"], "e": ev.guid, "g": t.guid})
        db.session.commit()
    return t


def encounter(client, as_user, who=None):
    as_user(who or doctor())
    assert new_encounter(client).status_code == 303
    return last_target("skapad").target_id


def new_decision(client, enc, **form):
    tok = csrf(client)
    data = {"csrf_token": tok, "summary": "Diabetes typ 2. Metformin. Nytt HbA1c om tre månader.",
            "description": "Förhöjt HbA1c", "underlag": [f"Observation/{OBS}/_history/1"],
            f"fynd::Observation/{OBS}/_history/1": "över målvärdet",
            "problem_codes": "5A11", "information": "Informerad om diagnosen.",
            "installning": "Vill börja med levnadsvanor."}
    data.update(form)
    return client.post(f"/journal/patient/{PATIENT}/vardkontakt/{enc}/beslut", data=data)


def order(client, dec, version=1, **form):
    tok = csrf(client)
    data = {"csrf_token": tok, "version": str(version), "plan_definition_guid": PD,
            "reason_text": "Uppföljning av diabetesbeslutet", "notes": "Om tre månader"}
    data.update(form)
    return client.post(f"/journal/patient/{PATIENT}/beslut/{dec}/bestall", data=data)


def refused(r, status, code, text_part=""):
    body = r.get_data(as_text=True)
    assert r.status_code == status, body
    assert f"<code>{code}</code>" in body, body
    assert text_part in body, body


def decisions_in_cdr(world):
    return {i: vs for (t, i), vs in world.cdr.store.items()
            if t == "ClinicalImpression" and decision_mod.is_decision(vs[0])}


# ================================================================ the done-criterion

def test_the_chain_order_result_vidimering_decision_new_order_traced_both_ways(
        client, as_user, dworld):
    # beställning -> svar -> vidimering: the result of order SR_ORIGIN, vidimerad
    task()
    enc = encounter(client, as_user)
    # -> beslut
    r = new_decision(client, enc)
    assert r.status_code == 303, r.get_data(as_text=True)
    ev = last_target("skapad")
    assert (ev.post_kind, ev.target_type, ev.encounter_guid, ev.agent_role) == \
        ("beslut", "ClinicalImpression", enc, "doctor")
    dec = ev.target_id
    ci = dworld.cdr.store[("ClinicalImpression", dec)][0]
    assert ci["meta"]["profile"] == [decision_mod.PROFILE]
    assert ci["encounter"] == {"reference": f"Encounter/{enc}"}
    assert ci["supportingInfo"][0]["reference"] == f"Observation/{OBS}/_history/1"
    assert ci["finding"] == [{"item": {"reference": {"reference": f"Observation/{OBS}/_history/1"}},
                              "basis": "över målvärdet"}]
    # problem -> Condition via icd11, which was told THIS decision and encounter
    (create,) = dworld.icd.creates()
    assert (create[3]["clinical_impression_guid"], create[3]["decision_encounter_guid"],
            create[3]["patient_org_guid"]) == (dec, enc, UNIT_A)
    (prob,) = ci["problem"]
    assert prob["identifier"]["system"] == "https://cdr.pdhc.se/fhir/Condition"
    assert prob["identifier"]["assigner"] == {"display": "cdr2"}
    assert "reference" not in prob          # logical: the Condition is in cdr2
    assert decision_mod.patient_info(ci) == ("Informerad om diagnosen.",
                                             "Vill börja med levnadsvanor.")
    # sign, then -> ny beställning with supportingInfo -> the decision version
    assert act(client, "beslut", dec, "signera", 1).status_code == 303
    assert last_target("signerad").post_kind == "beslut"
    r = order(client, dec)
    assert r.status_code == 303, r.get_data(as_text=True)
    (o,) = dworld.req.orders
    assert o["supporting_info"] == [f"ClinicalImpression/{dec}/_history/1"]
    assert o["encounter_guid"] == enc
    sent = [c for c in dworld.req.calls if c[0] == "POST"][0][3]
    assert sent["requesting_org_guid"] == UNIT_A
    assert sent["reason"] == [{"concept": {"text": "Uppföljning av diabetesbeslutet"}}]

    html = page(client)
    post = html.split(f'id="post-{dec}"', 1)[1].split("</article>", 1)[0]
    # decision -> the result it rests on -> the ORIGINATING order
    assert f"Observation/{OBS}/_history/1" in post and "HbA1c" in post
    assert f"ServiceRequest/{SR_ORIGIN[:8]}" in post
    assert "vidimerad av Doktor Två" in post
    # decision -> the order it created (read back from request)
    assert f"ServiceRequest/{o['guid'][:8]}" in post and "grundad på beslutets version 1" in post
    # result -> the decision that cites it
    vid = html.split('id="vidimering"', 1)[1]
    assert f'<a href="#post-{dec}">Underlag för beslut</a>' in vid
    assert f"ServiceRequest/{SR_ORIGIN[:8]}" in vid
    # the order the page lists is the one request holds, asked by supporting-info
    q = [c for c in dworld.req.calls if c[0] == "GET" and "/patients/" in c[1]]
    assert q and q[-1][3] == {"supporting-info": "ClinicalImpression"}


# ================================================================ who may decide

def test_a_nurse_at_the_unit_is_refused_and_nothing_is_written(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)
    as_user(nurse())
    n_ev, n_w = JournalEvent.query.count(), len(dworld.cdr.writes())
    refused(new_decision(client, enc), 403, "beslut_role", "inte av sjuksköterskor")
    assert JournalEvent.query.count() == n_ev and len(dworld.cdr.writes()) == n_w
    assert dworld.icd.calls == []
    # and the form is not offered to her
    assert "Nytt medicinskt beslut" not in page(client)


def test_a_nurse_cannot_sign_correct_or_order_from_a_decision(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)
    assert new_decision(client, enc).status_code == 303
    dec = last_target("skapad").target_id
    as_user(nurse())
    refused(act(client, "beslut", dec, "signera", 1), 403, "beslut_role")
    # the URL slug does not decide the kind: record's own events do
    refused(act(client, "anteckning", dec, "signera", 1), 403, "beslut_role")
    refused(order(client, dec), 403, "beslut_role")
    assert dworld.req.orders == []
    html = page(client)
    assert f"/{PATIENT}/beslut/{dec}/signera" not in html
    assert f"/{PATIENT}/beslut/{dec}/bestall" not in html


def test_a_doctor_at_another_unit_is_refused_at_the_patient_gate(client, as_user, dworld):
    enc = encounter(client, as_user)
    from app.tests.journal_harness import UNIT_B
    as_user(doctor(affiliations=[{"care_unit_guid": UNIT_B, "care_unit_name": "B",
                                  "role": "doctor"}]))
    assert new_decision(client, enc).status_code == 403
    assert dworld.icd.calls == []


def test_su_may_decide_sign_and_order_but_not_countersign(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)
    as_user(SU2F)
    assert "Nytt medicinskt beslut" in page(client)
    r = new_decision(client, enc)
    assert r.status_code == 303, r.get_data(as_text=True)
    ev = last_target("skapad")
    # an SU has no unit: the decision is written at its ENCOUNTER's unit, so
    # it has an author unit for eps's spärr check like every other post
    assert (ev.agent_role, ev.unit_guid, ev.post_kind) == ("su_admin", UNIT_A, "beslut")
    assert dworld.cdr.writes()[-1][2]["X-Patient-Org-Guid"] == UNIT_A
    dec = ev.target_id
    assert act(client, "beslut", dec, "signera", 1).status_code == 303
    as_user(SU2F)
    refused(act(client, "beslut", dec, "kontrasignera", 1), 403, "role")
    assert order(client, dec).status_code == 303
    sent = [c for c in dworld.req.calls if c[0] == "POST"][0][3]
    assert "requesting_org_guid" not in sent
    # a doctor at the unit reads it and may countersign the SU's signature
    as_user(doctor2())
    assert act(client, "beslut", dec, "kontrasignera", 1).status_code == 303


def test_su_still_cannot_sign_a_plain_note(client, as_user, dworld):
    enc = encounter(client, as_user)
    assert new_note(client, enc).status_code == 303
    note = last_target("skapad").target_id
    as_user(SU2F)
    refused(act(client, "anteckning", note, "signera", 1), 403, "role", "inte skapa")


def test_only_the_author_or_su_corrects_a_decision_and_the_refs_stay(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)
    assert new_decision(client, enc).status_code == 303
    dec = last_target("skapad").target_id
    as_user(doctor2())
    refused(act(client, "beslut", dec, "ratta", 1, summary="x", reason="r"), 403, "not_author")
    as_user(doctor())
    r = act(client, "beslut", dec, "ratta", 1, summary="Rättad bedömning.",
            information="Informerad igen.", reason="Förtydligande")
    assert r.status_code == 303, r.get_data(as_text=True)
    v1, v2 = dworld.cdr.store[("ClinicalImpression", dec)]
    assert v2["summary"] == "Rättad bedömning."
    assert (v2["supportingInfo"], v2["problem"], v2["finding"]) == \
        (v1["supportingInfo"], v1["problem"], v1["finding"])
    assert decision_mod.is_decision(v2)
    assert decision_mod.patient_info(v2) == ("Informerad igen.", "")
    assert last_target("rattad").post_kind == "beslut"
    # voiding keeps it a decision, and nothing can be ordered from it
    assert act(client, "beslut", dec, "makulera", 2, reason="Fel patient").status_code == 303
    assert decision_mod.is_decision(dworld.cdr.store[("ClinicalImpression", dec)][-1])
    refused(order(client, dec, version=3), 409, "voided")


# ================================================================ underlag and beslut-1

def test_beslut_1_a_decision_needs_traceable_grounds(client, as_user, dworld):
    enc = encounter(client, as_user)
    refused(new_decision(client, enc, underlag=[], problem_codes=""), 400, "beslut_1")
    assert dworld.icd.calls == [] and not decisions_in_cdr(dworld)


def test_a_result_not_yet_vidimerad_cannot_be_underlag(client, as_user, dworld):
    task(OBS_OPEN, completed=False)
    enc = encounter(client, as_user)
    refused(new_decision(client, enc, underlag=[f"Observation/{OBS_OPEN}/_history/1"],
                         problem_codes=""), 400, "underlag", "vidimera svaret först")
    refused(new_decision(client, enc, underlag=[f"Observation/{OBS}/_history/1"],
                         problem_codes=""), 400, "underlag", "inte ett vidimerat svar")
    refused(new_decision(client, enc, underlag=["Observation/not-versioned"],
                         problem_codes=""), 400, "form")
    assert not decisions_in_cdr(dworld)


def test_a_journal_post_version_is_underlag_and_must_exist(client, as_user, dworld):
    enc = encounter(client, as_user)
    assert new_note(client, enc).status_code == 303
    note = last_target("skapad").target_id
    r = new_decision(client, enc, underlag=[f"ClinicalImpression/{note}/_history/1"],
                     problem_codes="")
    assert r.status_code == 303, r.get_data(as_text=True)
    refused(new_decision(client, enc, underlag=[f"ClinicalImpression/{note}/_history/7"],
                         problem_codes=""), 400, "underlag", "versionen finns inte")
    refused(new_decision(client, enc, underlag=[f"Encounter/{uuid.uuid4()}/_history/1"],
                         problem_codes=""), 400, "underlag", "inte en journalpost")


def test_the_form_offers_vidimerade_results_only(client, as_user, dworld):
    task()
    task(OBS_OPEN, completed=False)
    encounter(client, as_user)
    html = page(client)
    form = html.split("Nytt medicinskt beslut", 1)[1].split("</details>", 1)[0]
    assert f'value="Observation/{OBS}/_history/1"' in form
    assert f"Observation/{OBS_OPEN}" not in form


def test_a_decision_needs_its_encounter_and_not_a_voided_one(client, as_user, dworld):
    task()
    refused(new_decision(client, str(uuid.uuid4())), 404, "no_post")
    enc = encounter(client, as_user)
    assert act(client, "vardkontakt", enc, "makulera", 1, reason="fel").status_code == 303
    refused(new_decision(client, enc), 409, "voided", "nya beslut")


# ================================================================ icd11

def test_every_code_is_checked_before_any_condition_is_written(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)
    dworld.icd.reject = {"ZZ99"}
    refused(new_decision(client, enc, problem_codes="5A11\nZZ99"), 422, "icd11_code", "ZZ99")
    assert dworld.icd.creates() == [] and not decisions_in_cdr(dworld)


def test_a_failure_after_a_written_condition_names_it(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)
    dworld.icd.fail_create_on = {"BA00"}
    r = new_decision(client, enc, problem_codes="5A11\nBA00")
    assert r.status_code == 502
    body = r.get_data(as_text=True)
    assert "Redan registrerade diagnoser (cdr2): Condition/" in body and "INTE sparades" in body
    assert not decisions_in_cdr(dworld)


def test_an_unset_icd11_url_refuses_codes_by_name_but_not_a_decision_without_them(
        client, as_user, dworld, app):
    task()
    enc = encounter(client, as_user)
    app.config["ICD11_BASE_URL"] = ""
    refused(new_decision(client, enc), 503, "not_configured", "ICD11_BASE_URL")
    assert new_decision(client, enc, problem_codes="").status_code == 303


# ================================================================ the follow-up order

def test_an_order_needs_a_signed_current_version(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)
    assert new_decision(client, enc).status_code == 303
    dec = last_target("skapad").target_id
    refused(order(client, dec), 409, "unsigned", "Signera beslutet")
    assert act(client, "beslut", dec, "signera", 1).status_code == 303
    refused(order(client, dec, version=2), 409, "stale_version")
    refused(order(client, dec, plan_definition_guid="nope"), 400, "form")
    assert dworld.req.orders == []
    assert order(client, dec).status_code == 303


def test_an_order_cannot_be_made_from_a_plain_note(client, as_user, dworld):
    enc = encounter(client, as_user)
    assert new_note(client, enc).status_code == 303
    note = last_target("skapad").target_id
    refused(order(client, note), 400, "not_decision")


def test_request_down_is_named_and_the_decision_still_shows(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)
    assert new_decision(client, enc).status_code == 303
    dec = last_target("skapad").target_id
    assert act(client, "beslut", dec, "signera", 1).status_code == 303
    dworld.req.down = True
    refused(order(client, dec), 503, "request", "ingen beställning")
    html = page(client)
    assert f'id="post-{dec}"' in html
    assert "kunde inte hämtas från request.pdhc" in html


# ================================================================ the database

def _row(**over):
    d = {"guid": str(uuid.uuid4()), "activity": "skapad", "target_type": "ClinicalImpression",
         "target_id": "d1", "target_version": 1, "target_ref": "ClinicalImpression/d1/_history/1",
         "patient_guid": PATIENT, "agent_user_guid": str(uuid.uuid4()), "agent_role": "doctor",
         "unit_guid": UNIT_A, "post_kind": "beslut",
         "recorded_at": datetime.now(timezone.utc)}
    d.update(over)
    return d


def _insert(d):
    db.session.execute(text(f"INSERT INTO journal_provenance ({', '.join(d)}) "
                            f"VALUES ({', '.join(':' + k for k in d)})"), d)
    db.session.commit()


@pytest.mark.parametrize("label,over", [
    ("nurse creates a decision", {"agent_role": "nurse"}),
    ("nurse signs a decision", {"agent_role": "nurse", "activity": "signerad",
                                "second_factor_method": "totp"}),
    ("decision kind on an Encounter", {"target_type": "Encounter",
                                       "target_ref": "Encounter/d1/_history/1"}),
    ("unknown kind", {"post_kind": "annat"}),
    ("SU creates a plain note", {"agent_role": "su_admin", "unit_guid": None,
                                 "post_kind": None}),
    ("SU countersigns a decision", {"agent_role": "su_admin", "unit_guid": None,
                                    "activity": "kontrasignerad",
                                    "second_factor_method": "passkey"}),
])
def test_the_database_refuses_a_decision_event_breaking_the_rule(app, label, over):
    with pytest.raises(Exception, match="(?i)constraint|check"):
        _insert(_row(**over))
    db.session.rollback()


@pytest.mark.parametrize("over", [
    {}, {"agent_role": "su_admin", "unit_guid": None},
    {"agent_role": "su_admin", "unit_guid": UNIT_A, "activity": "signerad",
     "second_factor_method": "passkey"},
    {"post_kind": None},                    # a plain note by a doctor
    {"post_kind": None, "agent_role": "nurse"},
])
def test_the_database_accepts_the_rule(app, over):
    _insert(_row(**over))


def test_pure_may_decide_table():
    from app.journal.service import Actor
    A = lambda **k: Actor(user_guid="u", display="d", **k)  # noqa: E731
    assert decision_mod.may_decide(A(role="doctor", unit_guid=UNIT_A))
    assert decision_mod.may_decide(A(role="su_admin", su=True))
    assert not decision_mod.may_decide(A(role="nurse", unit_guid=UNIT_A))
    assert not decision_mod.may_decide(A(role="doctor", unit_guid=""))
    assert not decision_mod.may_decide(A(role="other", unit_guid=UNIT_A))
