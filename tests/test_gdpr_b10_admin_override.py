"""DPIA blocker B-10 (GDPR step 4): the admin-override (break-glass) path.

1. ``POST /admin-read-attest`` requires the session's CSRF token.
2. The attested reason kept in the session expires after
   ``ADMIN_READ_REASON_TTL_SECONDS`` (default 30 minutes); an expired reason is
   removed and the operator must attest again. A per-request
   ``X-Admin-Read-Reason`` header still works for API callers.
3. An admin-override request whose ``dashboard_audit`` row cannot be stored is
   refused with 503 (fail closed); clinical data is never served unaudited.

Synthetic guids and in-memory SQLite only; no health data.
"""
from __future__ import annotations

import time

import pytest
import sqlalchemy
from flask import g, jsonify

import app.routes.charts as charts
import app.routes.picker as picker
from app import create_app
from app.models import DashboardAudit, db
from app.services import admin_attest
from app.services.audit import audit_read

PATIENT = "00000000-0000-4000-8000-0000000000b1"
TOKEN = "b10-test-token"
SECRET_POINT = "B10-SENTINEL-VALUE"


def _app(**extra):
    app = create_app({
        "TESTING": True,
        "DATABASE_URL": "sqlite:///:memory:",
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {
            "connect_args": {"check_same_thread": False},
            "poolclass": sqlalchemy.pool.StaticPool,
        },
        "AUTH_MODE": "off",   # dev SU: is_admin, so every read is an override
        **extra,
    })
    with app.app_context():
        db.create_all()
    return app


class _FakeCdr:
    base_url = "https://cdr.example.invalid"

    def __init__(self):
        self.calls = []

    def patient_summary(self, guid, orgs, *, is_admin=False, reason=None):
        self.calls.append((guid, is_admin, reason))
        return [{"code": SECRET_POINT, "unit": "", "count": 1}]

    def list_org_patients(self, orgs, *, is_admin=False, reason=None):
        self.calls.append(("list", is_admin, reason))
        return []


@pytest.fixture
def fake(monkeypatch):
    f = _FakeCdr()
    monkeypatch.setattr(charts, "build_client", lambda: f)
    monkeypatch.setattr(picker, "build_client", lambda: f)
    return f


def _with_token(c):
    with c.session_transaction() as s:
        s["_csrf_token"] = TOKEN


def _audit_rows(app):
    with app.app_context():
        return [(r.event_type, r.response_status, r.admin_justification)
                for r in DashboardAudit.query.all()]


# ---------------------------------------------------------------------------
# (a) CSRF on POST /admin-read-attest
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sent", [None, "", "wrong-token"])
def test_attest_without_a_valid_csrf_token_is_refused(sent, fake):
    app = _app()
    c = app.test_client()
    _with_token(c)
    data = {"reason": "covering colleague"}
    if sent is not None:
        data["csrf_token"] = sent
    r = c.post("/admin-read-attest", data=data)
    assert r.status_code == 400
    assert r.get_json()["code"] == "CSRF_INVALID"
    with c.session_transaction() as s:
        assert "admin_read_reason" not in s
        assert "admin_read_reason_expires_at" not in s
    # The refused attempt is itself audited, but not as an override.
    assert _audit_rows(app) == [("read", 400, None)]
    # ...and it did not open the gate.
    assert c.get(f"/api/v1/patient/{PATIENT}/parameters").status_code == 428
    assert fake.calls == []


def test_attest_in_a_session_with_no_token_minted_is_refused(fake):
    c = _app().test_client()
    r = c.post("/admin-read-attest", json={"reason": "x"},
               headers={"X-CSRF-Token": TOKEN})
    assert r.status_code == 400


def test_attest_forms_carry_the_csrf_token(fake):
    c = _app().test_client()
    html = c.get("/select").get_data(as_text=True)
    assert "attestation required" in html
    with c.session_transaction() as s:
        tok = s["_csrf_token"]
    assert f'name="csrf_token" value="{tok}"' in html
    page = c.get(f"/patient/{PATIENT}/charts").get_data(as_text=True)
    assert '"X-CSRF-Token"' in page and tok in page


# ---------------------------------------------------------------------------
# (b) a valid attestation is stored with an expiry
# ---------------------------------------------------------------------------

def test_valid_csrf_attest_succeeds_and_sets_a_30_minute_expiry(fake):
    app = _app()
    c = app.test_client()
    _with_token(c)
    before = time.time()
    r = c.post("/admin-read-attest", data={"reason": "covering colleague",
                                           "csrf_token": TOKEN})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    with c.session_transaction() as s:
        assert s["admin_read_reason"] == "covering colleague"
        exp = s["admin_read_reason_expires_at"]
    assert admin_attest.ADMIN_READ_REASON_TTL_SECONDS == 1800
    assert before + 1800 <= exp <= time.time() + 1800
    r = c.get(f"/api/v1/patient/{PATIENT}/parameters")
    assert r.status_code == 200
    assert fake.calls[-1] == (PATIENT, True, "covering colleague")
    assert ("admin_override", 200, "covering colleague") in _audit_rows(app)


def test_json_attest_with_header_token_succeeds(fake):
    c = _app().test_client()
    _with_token(c)
    r = c.post("/admin-read-attest", json={"reason": "x"},
               headers={"X-CSRF-Token": TOKEN})
    assert r.status_code == 200


def test_ttl_is_configurable_by_env(monkeypatch, fake):
    monkeypatch.setenv("ADMIN_READ_REASON_TTL_SECONDS", "60")
    c = _app().test_client()
    _with_token(c)
    before = time.time()
    c.post("/admin-read-attest", data={"reason": "x", "csrf_token": TOKEN})
    with c.session_transaction() as s:
        exp = s["admin_read_reason_expires_at"]
    assert before + 60 <= exp <= time.time() + 60


@pytest.mark.parametrize("bad", ["0", "-5", "soon"])
def test_a_bad_ttl_falls_back_to_the_default(monkeypatch, bad):
    monkeypatch.setenv("ADMIN_READ_REASON_TTL_SECONDS", bad)
    with _app().app_context():
        assert admin_attest.ttl_seconds() == 1800


# ---------------------------------------------------------------------------
# (c) an expired justification is rejected and cleared
# ---------------------------------------------------------------------------

def test_expired_justification_is_rejected_and_cleared(monkeypatch, fake):
    c = _app().test_client()
    _with_token(c)
    c.post("/admin-read-attest", data={"reason": "covering colleague",
                                       "csrf_token": TOKEN})
    assert c.get(f"/api/v1/patient/{PATIENT}/parameters").status_code == 200
    n_calls = len(fake.calls)

    real = time.time
    monkeypatch.setattr(admin_attest.time, "time", lambda: real() + 31 * 60)
    r = c.get(f"/api/v1/patient/{PATIENT}/parameters")
    assert r.status_code == 428
    assert r.get_json()["code"] == "ADMIN_READ_REASON_REQUIRED"
    assert len(fake.calls) == n_calls          # nothing fetched
    with c.session_transaction() as s:
        assert "admin_read_reason" not in s
        assert "admin_read_reason_expires_at" not in s


@pytest.mark.parametrize("expires_at", [None, "garbage", -1.0])
def test_undated_or_past_reason_in_the_session_does_not_count(expires_at, fake):
    c = _app().test_client()
    with c.session_transaction() as s:
        s["admin_read_reason"] = "old session"
        if expires_at is not None:
            s["admin_read_reason_expires_at"] = expires_at
    html = c.get("/select").get_data(as_text=True)
    assert "attestation required" in html
    assert fake.calls == []
    with c.session_transaction() as s:
        assert "admin_read_reason" not in s
        assert "admin_read_reason_expires_at" not in s


def test_expired_reason_also_gates_the_eps_review_queue(fake):
    c = _app().test_client()
    with c.session_transaction() as s:
        s["admin_read_reason"] = "old"
        s["admin_read_reason_expires_at"] = time.time() - 1
    r = c.get("/eps-granskning")
    assert r.status_code == 428 and 'id="rv-attest"' in r.get_data(as_text=True)


def test_per_request_header_still_works_without_a_session_reason(fake):
    c = _app().test_client()
    r = c.get(f"/api/v1/patient/{PATIENT}/parameters",
              headers={"X-Admin-Read-Reason": "api caller"})
    assert r.status_code == 200
    assert fake.calls[-1] == (PATIENT, True, "api caller")


# ---------------------------------------------------------------------------
# (d) audit write failure on an admin override fails closed
# ---------------------------------------------------------------------------

def _break_audit_commit(monkeypatch):
    def boom():
        raise sqlalchemy.exc.OperationalError("INSERT", {}, Exception("db down"))
    monkeypatch.setattr(db.session, "commit", boom)


def test_admin_override_read_with_failed_audit_is_refused(monkeypatch, fake):
    c = _app().test_client()
    _break_audit_commit(monkeypatch)
    r = c.get(f"/api/v1/patient/{PATIENT}/parameters",
              headers={"X-Admin-Read-Reason": "covering colleague"})
    assert r.status_code == 503
    assert r.get_json()["code"] == "AUDIT_WRITE_FAILED"
    assert SECRET_POINT not in r.get_data(as_text=True)


def test_picker_override_with_failed_audit_is_refused(monkeypatch, fake):
    c = _app().test_client()
    with c.session_transaction() as s:
        s["admin_read_reason"] = "covering colleague"
        s["admin_read_reason_expires_at"] = time.time() + 600
    _break_audit_commit(monkeypatch)
    r = c.get("/select")
    assert r.status_code == 503
    # The unlogged attestation is withdrawn: next time starts from a fresh one.
    with c.session_transaction() as s:
        assert "admin_read_reason" not in s


def test_attestation_whose_audit_row_fails_is_not_kept(monkeypatch, fake):
    c = _app().test_client()
    _with_token(c)
    _break_audit_commit(monkeypatch)
    r = c.post("/admin-read-attest", data={"reason": "x", "csrf_token": TOKEN})
    assert r.status_code == 503
    with c.session_transaction() as s:
        assert "admin_read_reason" not in s
        assert "admin_read_reason_expires_at" not in s


def test_override_required_with_failed_audit_is_refused(monkeypatch, fake):
    c = _app().test_client()
    _break_audit_commit(monkeypatch)
    assert c.get(f"/api/v1/patient/{PATIENT}/parameters").status_code == 503


def test_fail_closed_flag_and_plain_read_fail_open(monkeypatch):
    app = _app()

    @app.get("/_b10/plain/<guid>")
    @audit_read
    def plain(guid):
        return jsonify(points=[1, 2])

    @app.get("/_b10/strict/<guid>")
    @audit_read(fail_closed=True)
    def strict(guid):
        return jsonify(points=[1, 2])

    @app.get("/_b10/flagged/<guid>")
    @audit_read
    def flagged(guid):
        g._audit_fail_closed = True
        return jsonify(points=[1, 2])

    c = app.test_client()
    assert c.get(f"/_b10/strict/{PATIENT}").status_code == 200  # DB fine
    _break_audit_commit(monkeypatch)
    # A plain (non-override) read stays fail-open, as before B-10.
    assert c.get(f"/_b10/plain/{PATIENT}").status_code == 200
    assert c.get(f"/_b10/strict/{PATIENT}").status_code == 503
    assert c.get(f"/_b10/flagged/{PATIENT}").status_code == 503
