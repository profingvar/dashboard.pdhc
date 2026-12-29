"""SSO auth routes — mirrors gateway.pdhc/app/web/auth.py."""
from __future__ import annotations

import uuid
import requests as http_requests
from markupsafe import Markup
from flask import (
    Blueprint, current_app, request, redirect, url_for, session, flash,
    render_template_string,
)
from app.services.safe_redirect import safe_next
from app.auth import (
    initiate_sso_login, validate_sso_token, has_analysis_access,
    has_care_delivery_access, _upsert_local_user,
)

bp = Blueprint("auth", __name__, url_prefix="/auth")


@bp.get("/login")
def login():
    if current_app.config.get("AUTH_MODE", "off") == "off":
        return redirect(url_for("views.landing"))
    landing = url_for("views.landing")
    # DEBT-38: same-origin relative paths only (no open redirect).
    next_url = safe_next(request.args.get("next"), "") \
        or safe_next(session.pop("sso_next", None), "") or landing
    state = str(uuid.uuid4())
    session["sso_state"] = state
    session["sso_next"] = next_url
    return redirect(initiate_sso_login(next_url, state))


@bp.get("/callback")
def callback():
    if current_app.config.get("AUTH_MODE", "off") == "off":
        return redirect(url_for("views.landing"))
    token = request.args.get("token")
    state = request.args.get("state")
    if not token:
        flash("No token received from SSO.", "danger")
        return redirect(url_for("auth.login"))
    expected = session.pop("sso_state", None)
    # DEBT-38: a missing state on EITHER side must fail; `None == None` was a
    # login-CSRF bypass (callback hit with no state and no login started).
    if not state or not expected or state != expected:
        flash("Invalid state — please try again.", "danger")
        return redirect(url_for("auth.login"))
    blob = validate_sso_token(token)
    if not blob:
        flash("SSO token validation failed.", "danger")
        return redirect(url_for("auth.login"))
    # dashboard is a care-delivery service now (#543) with only a vestigial
    # analysis surface. Admit anyone who can reach SOME route — a care
    # relationship OR the analysis phase — so a pure care-delivery nurse can
    # log in (#546). The per-request route-aware loader (app.auth) then gates
    # each path; a user with neither is cleanly rejected here.
    # #1050: a professional with NO care unit may still sign in to reach
    # "Bjud in patient" when that is where they were going, so the page can
    # tell them why they cannot invite (the loader still gates every path).
    from urllib.parse import urlsplit
    from app.auth import _is_invite_path, has_invite_page_access
    going_to_invite = _is_invite_path(urlsplit(session.get("sso_next") or "").path)
    if not (has_care_delivery_access(blob) or has_analysis_access(blob)
            or (going_to_invite and has_invite_page_access(blob))):
        flash("Access denied — a care relationship or analysis-phase "
              "membership is required.", "danger")
        return redirect(url_for("auth.login"))
    _upsert_local_user(blob)
    session["sso_token"] = token
    session["access_blob"] = blob
    session.permanent = True
    landing = url_for("views.landing")
    next_url = safe_next(session.pop("sso_next", None), landing)
    return redirect(next_url)


@bp.get("/logout")
def logout():
    token = session.get("sso_token")
    base = (current_app.config.get("SSO_BASE_URL") or "").rstrip("/")

    # Revoke the JWT via the API (server-side)
    if token and current_app.config.get("AUTH_MODE", "off") == "sso" and base:
        try:
            http_requests.post(
                f"{base}/api/auth/logout",
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
        except Exception:
            current_app.logger.debug("SSO logout call failed (non-fatal)")

    session.clear()

    # Redirect to a logged-out page that also kills the SSO browser session
    # via a hidden auto-submit form POST to sso.pdhc /logout.
    return redirect(url_for("auth.logged_out"))


@bp.get("/logged-out")
def logged_out():
    base = (current_app.config.get("SSO_BASE_URL") or "").rstrip("/")
    sso_logout_url = f"{base}/logout" if base else ""
    return render_template_string(LOGGED_OUT_PAGE, sso_logout_url=sso_logout_url)


LOGGED_OUT_PAGE = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Logged out — dashboard</title>
<style>
  body { font-family: system-ui, sans-serif; display: flex; justify-content: center;
         align-items: center; min-height: 100vh; margin: 0; background: #f5f5f5; }
  .box { text-align: center; background: white; padding: 2rem 3rem; border-radius: 8px;
         box-shadow: 0 1px 4px rgba(0,0,0,.1); }
  a { color: #2563eb; text-decoration: none; font-weight: 600; }
</style>
</head>
<body>
<div class="box">
  <h2>You have been logged out</h2>
  <p><a href="/">Log in again</a></p>
</div>
{% if sso_logout_url %}
<iframe name="sso_frame" style="display:none;"></iframe>
<form id="ssoLogout" method="post" action="{{ sso_logout_url }}" target="sso_frame">
</form>
<script>document.getElementById('ssoLogout').submit();</script>
{% endif %}
</body>
</html>
"""
