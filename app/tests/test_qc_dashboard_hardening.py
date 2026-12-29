"""QC Batch #2 hardening (DEBT-37 / DEBT-38).

- INV-04 boot guards: create_app refuses AUTH_MODE=off, an empty/placeholder
  SECRET_KEY and an empty/SQLite DATABASE_URL outside testing/development.
- OAuth callback: a missing/empty `state`, or no state stored in the session,
  is rejected (the old `None == None` login-CSRF bypass).
- Open redirects: `/auth/login?next=` and `POST /admin-read-attest` `next`
  accept same-origin relative paths only.
- nurse_workspace.html escapes CDR-sourced values before innerHTML.
"""
from __future__ import annotations

import os
import re

import pytest
import sqlalchemy

import app as app_pkg
from app import create_app, InsecureConfigError
from app.models import db
from app.services.safe_redirect import is_safe_next, safe_next

# Obviously fake values, built at runtime (no secret-looking literals).
STRONG_KEY = "k" * 48
PG_URL = "postgresql+psycopg2://u:" + "p" * 8 + "@db.invalid:5432/x"

_SQLITE = {
    "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
    "SQLALCHEMY_ENGINE_OPTIONS": {
        "connect_args": {"check_same_thread": False},
        "poolclass": sqlalchemy.pool.StaticPool,
    },
}


@pytest.fixture
def prod_env(monkeypatch):
    """No dev/test escape hatch in the environment."""
    for var in ("TESTING", "DASHBOARD_ENV", "AUTH_MODE", "SECRET_KEY",
                "DATABASE_URL", "DASHBOARD_FIXTURES"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


# ---------------------------------------------------------------------------
# DEBT-37 / INV-04 boot guards
# ---------------------------------------------------------------------------

def test_auth_mode_defaults_to_sso(prod_env):
    app = create_app({"SECRET_KEY": STRONG_KEY, "DATABASE_URL": PG_URL})
    assert app.config["AUTH_MODE"] == "sso"
    assert app.config["SESSION_COOKIE_SECURE"] is True


def test_boot_refuses_auth_mode_off(prod_env):
    with pytest.raises(InsecureConfigError, match="AUTH_MODE"):
        create_app({"AUTH_MODE": "off", "SECRET_KEY": STRONG_KEY,
                    "DATABASE_URL": PG_URL})


def test_boot_refuses_auth_mode_off_from_environment(prod_env):
    prod_env.setenv("AUTH_MODE", "off")
    with pytest.raises(InsecureConfigError, match="AUTH_MODE"):
        create_app({"SECRET_KEY": STRONG_KEY, "DATABASE_URL": PG_URL})


@pytest.mark.parametrize("key", ["", "dev", "change-me", "changeme",
                                 "replace-me", "  DEV  "])
def test_boot_refuses_placeholder_secret_key(prod_env, key):
    with pytest.raises(InsecureConfigError, match="SECRET_KEY"):
        create_app({"SECRET_KEY": key, "DATABASE_URL": PG_URL})


def test_boot_refuses_missing_secret_key_env(prod_env):
    with pytest.raises(InsecureConfigError, match="SECRET_KEY"):
        create_app({"DATABASE_URL": PG_URL})


@pytest.mark.parametrize("url", ["", "sqlite:///:memory:", "sqlite:////tmp/x.db"])
def test_boot_refuses_empty_or_sqlite_database(prod_env, url):
    with pytest.raises(InsecureConfigError, match="DATABASE_URL"):
        create_app({"SECRET_KEY": STRONG_KEY, "DATABASE_URL": url})


def test_boot_error_never_echoes_the_secret(prod_env):
    with pytest.raises(InsecureConfigError) as ei:
        create_app({"AUTH_MODE": "off", "SECRET_KEY": STRONG_KEY,
                    "DATABASE_URL": PG_URL})
    assert STRONG_KEY not in str(ei.value) and PG_URL not in str(ei.value)


def test_development_env_opts_out(prod_env):
    prod_env.setenv("DASHBOARD_ENV", "development")
    app = create_app({"AUTH_MODE": "off", "DATABASE_URL": "sqlite:///:memory:"})
    assert app.config["AUTH_MODE"] == "off"
    assert app.config["SECRET_KEY"]  # dev fallback, never empty


def test_testing_config_opts_out(prod_env):
    app = create_app({"TESTING": True, "AUTH_MODE": "off",
                      "DATABASE_URL": "sqlite:///:memory:"})
    assert app.config["AUTH_MODE"] == "off"


def test_proxyfix_is_installed(prod_env):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app = create_app({"SECRET_KEY": STRONG_KEY, "DATABASE_URL": PG_URL})
    assert isinstance(app.wsgi_app, ProxyFix)
    assert (app.wsgi_app.x_for, app.wsgi_app.x_proto, app.wsgi_app.x_host) == (1, 1, 1)


def test_compose_requires_db_password():
    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    with open(os.path.join(root, "docker-compose.yml"), encoding="utf-8") as f:
        compose = f.read()
    assert "${DB_PASSWORD:?" in compose
    assert ":-changeme" not in compose


# ---------------------------------------------------------------------------
# DEBT-38 OAuth state (login CSRF)
# ---------------------------------------------------------------------------

def _sso_app():
    app = create_app({
        "TESTING": True, "AUTH_MODE": "sso", "SECRET_KEY": STRONG_KEY,
        "DATABASE_URL": "sqlite:///:memory:", **_SQLITE,
        "SSO_BASE_URL": "https://sso.invalid",
        "SSO_CALLBACK_URL": "https://dashboard.invalid/auth/callback",
    })
    with app.app_context():
        db.create_all()
    return app


@pytest.fixture
def sso_client(monkeypatch):
    import app.routes.auth as auth_routes
    calls = []
    monkeypatch.setattr(auth_routes, "validate_sso_token",
                        lambda tok: calls.append(tok) or None)
    app = _sso_app()
    with app.test_client() as c:
        c.validated = calls
        yield c


def _rejected(r):
    return r.status_code == 302 and r.headers["Location"].endswith("/auth/login")


def test_callback_without_state_and_no_login_started_is_rejected(sso_client):
    # The old bypass: no state in the URL AND none in the session (None == None).
    r = sso_client.get("/auth/callback?token=t")
    assert _rejected(r)
    assert sso_client.validated == []


def test_callback_with_empty_state_is_rejected(sso_client):
    with sso_client.session_transaction() as s:
        s["sso_state"] = ""
    r = sso_client.get("/auth/callback?token=t&state=")
    assert _rejected(r)
    assert sso_client.validated == []


def test_callback_missing_state_with_session_state_is_rejected(sso_client):
    with sso_client.session_transaction() as s:
        s["sso_state"] = "abc"
    r = sso_client.get("/auth/callback?token=t")
    assert _rejected(r)
    assert sso_client.validated == []


def test_callback_state_present_but_none_expected_is_rejected(sso_client):
    r = sso_client.get("/auth/callback?token=t&state=abc")
    assert _rejected(r)
    assert sso_client.validated == []


def test_callback_matching_state_reaches_token_validation(sso_client):
    with sso_client.session_transaction() as s:
        s["sso_state"] = "abc"
    sso_client.get("/auth/callback?token=t&state=abc")
    assert sso_client.validated == ["t"]  # CONTROL: the check is not a wall


# ---------------------------------------------------------------------------
# DEBT-38 open redirects
# ---------------------------------------------------------------------------

EVIL = ["https://evil.example/x", "//evil.example/x", "/\\evil.example",
        "\\\\evil.example", "javascript:alert(1)", "http:evil.example",
        "/\t/evil.example", " //evil.example", "evil.example/x"]


@pytest.mark.parametrize("target", EVIL)
def test_is_safe_next_rejects_offsite(target):
    assert not is_safe_next(target)
    assert safe_next(target, "/home") == "/home"


@pytest.mark.parametrize("target", ["/", "/journal/patient/abc?x=1#f",
                                    "/eps-granskning"])
def test_is_safe_next_accepts_same_origin_paths(target):
    assert is_safe_next(target)


@pytest.mark.parametrize("target", EVIL)
def test_login_next_offsite_is_not_stored(sso_client, target):
    r = sso_client.get("/auth/login", query_string={"next": target})
    assert r.status_code == 302
    with sso_client.session_transaction() as s:
        assert s["sso_next"] == "/"  # falls back to the landing page
        assert s["sso_state"]


def test_login_next_relative_path_is_kept(sso_client):
    sso_client.get("/auth/login", query_string={"next": "/journal/x"})
    with sso_client.session_transaction() as s:
        assert s["sso_next"] == "/journal/x"


def _admin_app():
    app = create_app({"TESTING": True, "AUTH_MODE": "off",
                      "DATABASE_URL": "sqlite:///:memory:", **_SQLITE})
    with app.app_context():
        db.create_all()
    return app


@pytest.mark.parametrize("target", EVIL)
def test_admin_read_attest_offsite_next_is_not_followed(target):
    c = _admin_app().test_client()
    with c.session_transaction() as s:   # B-10: CSRF on the attestation
        s["_csrf_token"] = "tok"
    r = c.post("/admin-read-attest", data={"reason": "test", "next": target,
                                           "csrf_token": "tok"})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert "Location" not in r.headers


def test_admin_read_attest_relative_next_is_followed():
    c = _admin_app().test_client()
    with c.session_transaction() as s:   # B-10: CSRF on the attestation
        s["_csrf_token"] = "tok"
    r = c.post("/admin-read-attest", data={"reason": "test",
                                           "next": "/eps-granskning",
                                           "csrf_token": "tok"})
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/eps-granskning")


# ---------------------------------------------------------------------------
# DEBT-38 nurse_workspace.html escaping
# ---------------------------------------------------------------------------

def _template(*parts):
    root = os.path.dirname(app_pkg.__file__)
    with open(os.path.join(root, "templates", *parts), encoding="utf-8") as f:
        return f.read()


def test_nurse_workspace_defines_an_html_escaper():
    html = _template("nurse_workspace.html")
    assert "function escapeHtml(" in html
    for ch in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
        assert ch in html


def test_nurse_workspace_interpolations_into_innerhtml_are_escaped():
    html = _template("nurse_workspace.html")
    # Every `${...}` inside an innerHTML template literal must go through
    # escapeHtml (or be a number formatted with toFixed, or a nested literal).
    for m in re.finditer(r"innerHTML\s*=\s*`(.*?)`;", html, re.S):
        body = m.group(1)
        for expr in re.findall(r"\$\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", body):
            ok = ("escapeHtml(" in expr or ".toFixed(" in expr
                  or expr.strip().startswith("v ?"))
            assert ok, f"unescaped interpolation into innerHTML: ${{{expr}}}"
    # The specific CDR-sourced fields named in the QC finding.
    for field in ("v.value", "e.display", "e.class", "e.count"):
        assert f"escapeHtml({field}" in html, field


def test_confirm_dialogs_do_not_interpolate_into_javascript():
    html = _template("journal", "patient.html")
    assert "confirm('" not in html  # attribute-decoded JS string injection
    assert html.count("onsubmit=\"return confirm(this.dataset.confirm);\"") >= 3
    vid = _template("journal", "vidimering.html")
    assert "confirm(this.dataset.confirm)" in vid
