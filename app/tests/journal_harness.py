"""Test harness for the journal moved from record.pdhc (#1064).

Ported from record.pdhc/tests/conftest.py. The differences are the point:

* AUTH_MODE=sso with `app.auth.validate_sso_token` patched to return the
  blob `as_user` set, and a session bearer — dashboard's AUTH_MODE=off loads
  a fixed SU, so record's DEV_BLOB trick does not exist here. The bearer the
  journal forwards to eps/icd11/request is the session's ("test-bearer").
* A journal_cutover row is written by default (the journal is ACTIVE);
  `dormant_app` leaves it out.
* The audit is dashboard_audit; `audit_rows()` reads it back in record's
  ReadAudit vocabulary (action, outcome, basis, detail).

Synthetic data only. NO personnummer anywhere in these fixtures.
"""
from __future__ import annotations

import copy
import json
from unittest.mock import patch

import pytest
import requests
import sqlalchemy

PATIENT = "0b5c6a1e-6f43-4d6f-9a51-3a2f2b8e0001"
UNIT_A = "aaaaaaaa-0000-4000-8000-00000000000a"
UNIT_B = "bbbbbbbb-0000-4000-8000-00000000000b"
BEARER = "test-bearer"
KEY = "dashboard-journal-write-key-tests"       # DASHBOARD_JOURNAL_WRITE_KEY
READ_KEY = "dashboard-read-key-tests"           # DASHBOARD_PDHC_SERVICE_KEY
RECORD_KEY = "record-on-behalf-key-tests"       # RECORD_DASHBOARD_KEY

BASES = {
    "IPS_BASE_URL": "https://eps.test",
    "CDR1_BASE_URL": "https://cdr.test",
    "REQUEST_BASE_URL": "https://request.test",
    "ICD11_BASE_URL": "https://icd11.test",
    "PLAN_BASE_URL": "https://plan.test",
    "SSO_BASE_URL": "https://sso.test",
    "RECORD_URL": "https://record.test",
}


def professional(role="doctor", unit=UNIT_A, **extra):
    b = {"user_guid": "11111111-1111-4111-8111-111111111111", "email": "lakare@test",
         "display_name": "Doktor Test", "user_type": "professional", "is_su_admin": False,
         "session_phases": ["request"],
         "affiliations": [{"care_unit_guid": unit, "care_unit_name": "Enhet A", "role": role}]}
    b.update(extra)
    return b


SU = {"user_guid": "22222222-2222-4222-8222-222222222222", "email": "su@test",
      "display_name": "SU Test", "user_type": "professional", "is_su_admin": True,
      "affiliations": []}


class FakeResponse:
    def __init__(self, status, body=None, headers=None, raw=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else b"")
        self.text = self.content.decode("utf-8", "replace")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return copy.deepcopy(self._body)


#: sso.pdhc's SEED_ROLES as GET /api/registry/roles returns them (to_dict)
SSO_SEED_ROLES = tuple(
    {"guid": f"00000000-0000-4000-8000-00000000000{i}", "code": c, "display_name": d,
     "zone": z, "permitted_phases": []}
    for i, (c, d, z) in enumerate((
        ("doctor", "Doctor", "care"), ("local_quality_assured", "Local quality-assured",
                                       "analysis"),
        ("nurse", "Nurse", "care"), ("other_analysis", "Other analysis phase", "analysis"),
        ("other_care", "Other care professional", "care"),
        ("quality_registry_reporter", "Quality registry reporter", "analysis"),
        ("researcher", "Researcher", "analysis"))))


class FakeServices:
    """eps `/clinics` for the D9 gate. Any other URL is a test bug."""

    def __init__(self):
        self.patient_units = [UNIT_A]
        self.eps_clinics_status = 200
        self.calls: list = []
        # #1065 C3: sso's role register (GET /api/registry/roles), as sso seeds it
        self.sso_roles = [dict(r) for r in SSO_SEED_ROLES]
        self.sso_status = 200

    def __call__(self, url, headers=None, params=None, timeout=None, allow_redirects=True):
        self.calls.append((url, dict(headers or {})))
        if url == "https://sso.test/api/registry/roles":
            if self.sso_status != 200:
                return FakeResponse(self.sso_status, {"error": "x"})
            assert (headers or {}).get("Authorization") == f"Bearer {BEARER}"
            assert "X-SSO-Client-Secret" not in (headers or {})
            return FakeResponse(200, self.sso_roles)
        if url.startswith("https://eps.test/") and url.endswith("/clinics"):
            if self.eps_clinics_status != 200:
                return FakeResponse(self.eps_clinics_status, {"error": "x"})
            return FakeResponse(200, [{"care_unit_guid": u, "name": "Enhet"}
                                      for u in self.patient_units])
        raise AssertionError(f"unexpected URL {url}")


class _Who:
    blob: dict = professional()


def _make_app(*, active: bool):
    from app import create_app
    from app.models import db
    app = create_app({
        "TESTING": True, "SECRET_KEY": "test", "AUTH_MODE": "sso",
        "SSO_CLIENT_ID": "c", "SSO_CLIENT_SECRET": "s",
        "DATABASE_URL": "sqlite:///:memory:",
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"check_same_thread": False},
                                      "poolclass": sqlalchemy.pool.StaticPool},
        "DASHBOARD_JOURNAL_WRITE_KEY": KEY, "DASHBOARD_PDHC_SERVICE_KEY": READ_KEY,
        "RECORD_DASHBOARD_KEY": RECORD_KEY, **BASES})
    with app.app_context():
        db.create_all()
        if active:
            cut_over(app)
    return app


def cut_over(app):
    """Write the journal_cutover row (what `flask journal-import --apply` does)."""
    from app.journal.models import JournalCutover, db
    with app.app_context():
        db.session.add(JournalCutover(source_service="record.pdhc", counts={}, digests={}))
        db.session.commit()


@pytest.fixture
def jwho():
    w = _Who()
    w.blob = professional()
    with patch("app.auth.validate_sso_token", side_effect=lambda tok: (
            copy.deepcopy(w.blob) if tok == BEARER else None)):
        yield w


@pytest.fixture
def app(jwho):
    a = _make_app(active=True)
    with a.app_context():
        yield a
        from app.models import db
        db.session.remove()


@pytest.fixture
def dormant_app(jwho):
    a = _make_app(active=False)
    with a.app_context():
        yield a


def _client_for(a):
    c = a.test_client()
    with c.session_transaction() as s:
        s["sso_token"] = BEARER
    return c


@pytest.fixture
def client(app):
    return _client_for(app)


@pytest.fixture
def dormant_client(dormant_app):
    return _client_for(dormant_app)


@pytest.fixture
def as_user(jwho):
    def _set(blob):
        jwho.blob = copy.deepcopy(blob)
    return _set


@pytest.fixture
def services(monkeypatch):
    fake = FakeServices()
    monkeypatch.setattr(requests, "get", fake)
    return fake


def csrf(client) -> str:
    with client.session_transaction() as s:
        s["_csrf_token"] = "tok"
    return "tok"


class AuditRow:
    """A dashboard_audit row read back in record's ReadAudit vocabulary."""

    def __init__(self, row):
        p = row.payload_snapshot or {}
        self.row = row
        self.event_type = row.event_type
        self.patient_guid = row.patient_guid
        self.at = row.timestamp
        self.action = p.get("action")
        self.outcome = p.get("outcome")
        self.basis = p.get("basis")
        self.detail = p.get("detail") or {}
        self.status = row.response_status
        self.user_guid = row.user_guid
        self.payload = p


def audit_rows(action=None, outcome=None) -> list:
    """The journal's rows in dashboard_audit, oldest first."""
    from app.models import DashboardAudit
    rows = (DashboardAudit.query
            .filter(DashboardAudit.event_type.like("journal_%"))
            .order_by(DashboardAudit.timestamp.asc()).all())
    out = [AuditRow(r) for r in rows]
    if action is not None:
        out = [r for r in out if r.action == action]
    if outcome is not None:
        out = [r for r in out if r.outcome == outcome]
    return out
