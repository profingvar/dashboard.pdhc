"""The limit verdict for ONE observation (D7, MDR IIa): the internal function
`app.dashboard.limit_verdict.observation_limit`, which the journal's
vidimering worklist calls in-process (app/vidimering/limits.ask).

Until #1064 step 6 this file tested the HTTP door
`GET /dashboard/record/observations/<id>/limit` that record.pdhc's worklist
used (#1056). The worklist moved here and the door was removed (B12); the
same assertions now run against the function, under the person's blob and
bearer as the worklist calls it, plus two tests that the door is gone.

Patched: the outbound
HTTP boundary (`requests.get`) answering as sso.pdhc and request.pdhc (the
CarePlans, which request.pdhc gives only to the professional's own bearer as
X-API-Key and refuses to a service key), and cdr1/eps through the same
client-level fakes the other limit-route tests use. Synthetic data only.
"""
from __future__ import annotations

import json

import pytest
import requests
import sqlalchemy

import app.routes.dashboard as dash
from app import create_app
from app.models import db
from app.tests.test_dashboard_events import CODE, _wire

SSO, REQ = "https://sso.test", "https://request.test"
TOKEN = "tok-professional-1056"
KEY = "record-dashboard-key-1056"
UNIT = "cccccccc-1056-4000-8000-00000000000a"
TX = "tx-glu"
P = "aaaaaaaa-1056-4000-8000-000000000001"
PATH = "/dashboard/record/observations/obs-1/limit"
RECORD = {"X-Source-Service": "record.pdhc", "X-Service-Key": KEY,
          "Authorization": f"Bearer {TOKEN}"}


def _blob(**kw):
    b = {"user_guid": "dddddddd-1056-4000-8000-000000000001", "email": "lak@example.test",
         "user_type": "professional", "is_su_admin": False, "session_phases": [],
         "affiliations": [{"role": "doctor", "care_unit_guid": UNIT,
                           "care_unit_name": "Vårdcentralen Test"}]}
    b.update(kw)
    return b


def _care_plan(lo="3.0", hi="10.0"):
    return {"care_plan_guid": "cp-1", "status": "active", "patient_guid": P, "goals": [],
            "plan_definition_snapshot": {"title": "Diabetes", "version": "3", "activities": [
                {"guid": "act", "transactions": [
                    {"guid": TX, "concept_guid": "concept-glu", "range_min": lo,
                     "range_max": hi, "concept_unit_name": "mmol/L"}]}]}}


class _Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body
        self.text = json.dumps(body)
        self.headers = {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class _Http:
    def __init__(self):
        self.blob = _blob()
        self.care_plans = [_care_plan()]
        self.request_down = False
        self.request_calls = []

    def get(self, url, headers=None, params=None, timeout=None, **kw):
        headers = headers or {}
        if url == f"{SSO}/api/auth/me/service":
            if headers.get("Authorization") != f"Bearer {TOKEN}":
                return _Resp(401, {"error": "invalid"})
            return _Resp(200, self.blob)
        if url == f"{REQ}/api/v1/careplans":
            self.request_calls.append(dict(headers))
            if "X-Service-Key" in headers:
                return _Resp(403, {"error": "service keys are not accepted"})
            if headers.get("X-API-Key") != TOKEN:
                return _Resp(401, {"error": "unauthenticated"})
            if self.request_down:
                return _Resp(503, {"error": "down"})
            return _Resp(200, {"careplans": self.care_plans})
        raise AssertionError(f"unexpected GET {url}")


class _Cdr1:
    base_url = "https://cdr.example"

    def __init__(self, value=12.0, version=1):
        self.value, self.version = value, version
        self.found = True

    def list_org_patients(self, orgs, *, is_admin=False, reason=None):
        return [{"guid": P}] if UNIT in orgs else []

    def observation_detail(self, guid, orgs, **kw):
        if not self.found or UNIT not in orgs:
            return None
        return {"patient_guid": P, "observation_guid": guid, "code": CODE,
                "version": self.version, "status": "final",
                "at": "2026-11-20T08:00:00Z", "org_guid": "org-perf", "value": self.value,
                "unit": "mmol/L", "ingest_raw_guid": "i", "received_at": None,
                "context_found": True, "context": {"transaction_guid": TX}}


@pytest.fixture
def world(monkeypatch):
    app = create_app({
        "TESTING": True, "DATABASE_URL": "sqlite:///:memory:",
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"check_same_thread": False},
                                      "poolclass": sqlalchemy.pool.StaticPool},
        "AUTH_MODE": "sso", "SSO_BASE_URL": SSO, "SSO_CLIENT_ID": "cid",
        "SSO_CLIENT_SECRET": "sec", "REQUEST_BASE_URL": REQ, "RECORD_DASHBOARD_KEY": KEY})
    with app.app_context():
        db.create_all()
    http, cdr = _Http(), _Cdr1()
    monkeypatch.setattr(requests, "get", http.get)
    _wire(monkeypatch, cdr)

    class W:
        pass
    w = W()
    w.app, w.http, w.cdr = app, http, cdr
    return w


def _judge(w, guid="obs-1", blob=None):
    """observation_limit as the worklist calls it: under the person's blob,
    with their bearer as the one request.pdhc gets (the loader sets both)."""
    from flask import g
    from app.dashboard.limit_verdict import observation_limit
    with w.app.test_request_context("/journal/vidimering"):
        g.access_blob = blob if blob is not None else _blob()
        g.forwarded_bearer = TOKEN
        return observation_limit(guid)


def _get(w, path=PATH, headers=RECORD, method="get"):
    with w.app.test_client() as c:
        r = getattr(c, method)(path, headers=headers)
        return r.status_code, r.get_json(silent=True), r


# ---------------------------------------------------------------- the function

def test_the_verdict_names_the_version_it_judged(world):
    ans = _judge(world)
    assert ans.status == 200, ans.body
    body = ans.body
    assert body["limit"]["status"] == "above" and body["limit"]["high"] == 10.0
    assert body["limit"]["sourceKind"] == "care_plan_range"
    assert (body["version"], body["value"], body["patient_guid"]) == (1, 12.0, P)
    assert (ans.audit_patient, ans.n_rows) == (P, 1)
    # the CarePlans were read with the PROFESSIONAL's bearer, not a key
    assert world.http.request_calls and all(
        h.get("X-API-Key") == TOKEN and "X-Service-Key" not in h
        for h in world.http.request_calls)


def test_inside_is_inside(world):
    world.cdr.value = 6.0
    assert _judge(world).body["limit"]["status"] == "inside"


def test_unreadable_care_plans_are_unknown_never_no_limit(world):
    world.http.request_down = True
    body = _judge(world).body
    assert body["limit"]["status"] == "unknown"
    assert any(u.startswith("limits:") for u in body["unavailable"])


def test_a_professional_at_another_unit_gets_the_same_404(world):
    ans = _judge(world, blob=_blob(affiliations=[
        {"role": "doctor", "care_unit_guid": "cccccccc-1056-4000-8000-0000000000bb"}]))
    assert ans.status == 404 and ans.body["error"] == "not_found"


def test_a_missing_observation_is_the_same_404(world):
    world.cdr.found = False
    ans = _judge(world)
    assert ans.status == 404 and ans.body["error"] == "not_found"
    assert world.http.request_calls == []          # no CarePlan read for nothing


def test_a_blocked_point_is_the_same_404(world, monkeypatch):
    class B:
        pass
    monkeypatch.setattr(dash, "sparr_state", lambda p: type("S", (), {"blocks": [B()],
                                                                       "checked": True})())
    monkeypatch.setattr(dash.ips_client, "filter_blocked_points", lambda pts, blocks: ([], []))
    ans = _judge(world)
    assert ans.status == 404 and ans.body["error"] == "not_found"
    assert world.http.request_calls == []


def test_an_account_without_a_basis_is_refused_before_cdr1(world):
    ans = _judge(world, blob=_blob(user_type="patient", affiliations=[]))
    assert ans.status == 403 and ans.body["error"] == "no_basis"


# ---------------------------------------------------------------- the door is gone (B12)

def test_records_old_limit_door_is_closed_to_record(world):
    """#1064 step 6: `/dashboard/record/` is no longer one of record's
    on-behalf prefixes, so record's key and a bearer open nothing there."""
    from app.auth import ON_BEHALF_SERVICES
    assert not any(p.startswith("/dashboard/") for p in ON_BEHALF_SERVICES["record.pdhc"][1])
    assert _get(world)[0] == 403
    assert world.http.request_calls == []


def test_the_route_no_longer_exists(world):
    rules = {r.rule for r in world.app.url_map.iter_rules()}
    assert not any(r.startswith("/dashboard/record/") for r in rules)


def test_a_non_ascii_key_is_a_refusal_not_a_500(world):
    """compare_digest raises TypeError on a non-ASCII str; bytes it is."""
    from app.auth import _on_behalf_outcome
    with world.app.test_request_context("/api/v1/journal/patients/" + P + "/encounters",
                                        headers=dict(RECORD, **{"X-Service-Key": "nyckel-åäö"})):
        assert _on_behalf_outcome(world.app) is False
