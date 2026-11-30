"""Auth + org-scoping.

AUTH_MODE=off  → loads a dev SU user (Rule 23, local dev only).
AUTH_MODE=sso  → OAuth-style flow against sso.pdhc, mirroring gateway.pdhc.

Validation is delegated to sso.pdhc /api/auth/me/service (no local HMAC),
matching gateway's working implementation.

Access gate (#463/D1, route-aware): the clinical dashboard's own routes
(/, /select, /patient/*, /api/v1/designs, /refresh) use the CARE-DELIVERY
gate — `is_su_admin` OR (professional with a care relationship, i.e. a
care-unit scope). The (soon-to-relocate to analyse.pdhc) analyse engine
routes keep the legacy *analysis* phase gate: `is_su_admin` OR
(`user_type == "professional"` AND `"analysis" in effective_phases`).

Rule 24: non-admin users are org-scoped to their affiliation care-units
(`scope_org_guids`); CDR1 enforces that scope on reads via X-Org-Guids.
"""
from __future__ import annotations

import hmac

import hashlib
from functools import wraps
from types import SimpleNamespace
from typing import Optional

import click
import requests
from flask import current_app, g, request, session, redirect, url_for, abort

from app.models import db, User


# ---------- helpers ----------

def _hash(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()


_DEV_BLOB = {
    "user_guid": "00000000-0000-0000-0000-000000000000",
    "email": "dev@local",
    "display_name": "Dev SU",
    "user_type": "professional",
    "is_su_admin": True,
    "effective_phases": ["analysis"],
    "organization_ids": [],
}


def _blob_to_user(blob: dict) -> SimpleNamespace:
    """Lightweight wrapper exposing the attributes routes expect."""
    return SimpleNamespace(
        guid=blob.get("user_guid"),
        username=blob.get("email") or blob.get("user_guid"),
        is_admin=bool(blob.get("is_su_admin")),
        is_su=bool(blob.get("is_su_admin")),
        org_ids=scope_org_guids(blob),
        blob=blob,
    )


def _phases(blob: dict) -> list:
    """Reform-canonical phases (M0 #415): prefer session_phases (Option C),
    fall back to the dual-emitted legacy effective_phases for pre-reform
    tokens."""
    return blob.get("session_phases") or blob.get("effective_phases") or []


def scope_org_guids(blob: dict) -> list:
    """Zone-1 read scope (M0 #415): affiliations[].care_unit_guid, and ONLY
    that. Public so route modules (nurse.py) share the same derivation. Zone-2
    (parent care organisation) is deliberately NOT folded in here.

    The dual-read fallback to the legacy organization_ids was REMOVED
    2026-11-14: those are SSO memberships, not care-unit assignments, and
    under the main rule (operator 2026-11-13) patients are reached through
    affiliated care units only. Removed once every professional had an
    affiliation. An empty scope is refused for a non-admin (access.py), never
    read as "unrestricted"."""
    affs = blob.get("affiliations") or []
    return [a["care_unit_guid"] for a in affs if a.get("care_unit_guid")]


def research_project_guids(blob: dict) -> list:
    """Reader-side research scope (M0 #415): the union of
    research_project_guids across the caller's affiliations, order-preserving.
    Only researcher affiliations carry projects (S9/#400), so no role filter
    is applied here. Intersected against the patient's
    consented_research_projects by ips's analysis-filter — never locally."""
    seen: set = set()
    out: list = []
    for a in blob.get("affiliations") or []:
        for guid in a.get("research_project_guids") or []:
            if guid not in seen:
                seen.add(guid)
                out.append(guid)
    return out


def has_analysis_access(blob: Optional[dict]) -> bool:
    if not blob:
        return False
    if blob.get("is_su_admin"):
        return True
    return (
        blob.get("user_type") == "professional"
        and "analysis" in _phases(blob)
    )


# ---- #463 / #462 D1: care-delivery front door ----------------------------
#
# The rebuilt dashboard is a CLINICAL tool. Its own routes must be reachable
# by a treating clinician WITHOUT the 'analysis' phase — access is a care
# relationship, not an analysis grant. The (soon-to-relocate to analyse.pdhc)
# analyse engine keeps the analysis-phase gate. Rather than touch every
# analyse route, the SSO gate is route-aware: clinical paths → care-delivery,
# everything else → analysis phase (unchanged).

def _is_clinical_path(path: str) -> bool:
    """The clinical dashboard's own routes (care-delivery gated)."""
    return (
        path == "/"
        or path == "/refresh"
        or path.startswith("/select")
        or path.startswith("/patient/")
        or path.startswith("/api/v1/patient/")
        or path.startswith("/api/v1/designs")
        # #546 nurse-fold: the nurse single-patient views are point-of-care
        # (care-delivery), not analysis-phase. A treating clinician with a
        # care relationship reaches them without the 'analysis' phase; the
        # reads are care-unit-scoped + spärr-filtered per patient (nurse.py).
        or path.startswith("/api/nurse/")
        # #543/#546: dashboard is a care-delivery-only service now (the group
        # engine moved to analyse.pdhc). The nurse workspace PAGE + its
        # /workspace entry are care-delivery too, matching the /api/nurse data,
        # so a pure care-delivery nurse can actually open the UI.
        or path == "/workspace"
        or path.startswith("/nurse")
        # #1044: the EPS review queue. A care action on the professional's own
        # care units, so care-delivery like the rest of the clinical surface;
        # left out of this list it would fall to the analysis-phase gate below
        # and lock out a treating nurse who holds no analysis phase.
        or path == "/eps-granskning"
        or path.startswith("/eps-granskning/")
    )


def _is_patient_dashboard_path(path: str) -> bool:
    """The patient dashboard's own routes, which admit BOTH bases.

    Every other clinical path here is care-delivery ONLY. These are not: the
    operator's plan allows exactly two cases — a treating physician or nurse
    in the patient's organisation (care), and secondary use — and both see
    full identity.

    So the door is the UNION, and the narrowing happens one layer in:
    `app/dashboard/access.py` determines WHICH basis applied, refuses by a
    named code when neither does, and records the basis on the PDL audit row.
    Widening here without that layer would be a real loosening; with it, this
    is the gate deciding "may you knock" and access.py deciding "may you
    enter", which is the split the rest of the platform already uses.
    """
    return path.startswith("/dashboard/") or path == "/dashboard"


def has_care_delivery_access(blob: Optional[dict]) -> bool:
    """Care-delivery baseline for the clinical dashboard (#463/D1).

    Access = an SU admin, OR a professional with a care relationship — i.e.
    at least one care-unit scope (affiliations[].care_unit_guid, dual-read
    to legacy organization_ids via ``scope_org_guids``). This REPLACES the
    analysis-phase gate as the dashboard's front door: a treating clinician
    no longer needs the 'analysis' phase to view their own patients. Spärr
    is enforced per-patient on the read side (operator #469 Q1); the
    vårdrelation model is confirmed with legal (#437)."""
    if not blob:
        return False
    if blob.get("is_su_admin"):
        return True
    if blob.get("user_type") != "professional":
        return False
    return bool(scope_org_guids(blob))


def _is_invite_path(path: str) -> bool:
    """#1050 "Bjud in patient"."""
    return path == "/bjud-in-patient" or path.startswith("/bjud-in-patient/")


def has_invite_page_access(blob: Optional[dict]) -> bool:
    """#1050: an SU admin or ANY professional reaches the invite page, even
    one with no care unit, so that person is TOLD why they cannot invite
    (routes/invite.py) instead of getting a bare 403. Who may invite for
    which unit is decided there, and again by eps and sso with the same
    bearer. A patient or other non-professional is refused here."""
    if not blob:
        return False
    return bool(blob.get("is_su_admin")) or blob.get("user_type") == "professional"


def _is_journal_path(path: str) -> bool:
    """#1064: the journal (moved from record.pdhc) and its read API.

    CARE-DELIVERY ONLY. The secondary-use basis that opens the patient
    dashboard (`_is_patient_dashboard_path`) must NEVER open the journal, so
    this is checked FIRST and admits only `has_care_delivery_access`. It is
    the outer door: app/journal/access.py then applies record's D9 gate (the
    role read from the affiliation at the PATIENT's unit) on every patient
    route, which dashboard's own patient gate does not."""
    return (path == "/journal" or path.startswith("/journal/")
            or path.startswith("/api/v1/journal/")
            or path.startswith("/api/v1/patient-extract/"))


def _is_loggkontroll_path(path: str) -> bool:
    """#1045 loggkontroll."""
    return path == "/loggkontroll" or path.startswith("/loggkontroll/")


def _dashboard_access_allowed(path: str, blob: Optional[dict]) -> bool:
    """Route-aware gate (#463/D1): clinical routes need care-delivery
    access; the analyse engine's routes keep the analysis-phase gate until
    they relocate to analyse.pdhc."""
    if _is_journal_path(path):
        # #1064: before every other branch, so no wider rule can admit it.
        return has_care_delivery_access(blob)
    if _is_invite_path(path):
        return has_invite_page_access(blob)
    if _is_loggkontroll_path(path):
        # #1045: SU or any professional knocks, so a professional is TOLD
        # why they may not review (routes/loggkontroll.may_review decides).
        return has_invite_page_access(blob)
    if _is_patient_dashboard_path(path):
        # Both bases; see _is_patient_dashboard_path. access.py narrows.
        return has_care_delivery_access(blob) or has_analysis_access(blob)
    if _is_clinical_path(path):
        return has_care_delivery_access(blob)
    return has_analysis_access(blob)


# ---------- SSO calls ----------

def validate_sso_token(token: str) -> Optional[dict]:
    """Call sso.pdhc /api/auth/me/service with the bearer + service creds.
    Returns the access blob or None on failure. Mirrors gateway."""
    base = current_app.config.get("SSO_BASE_URL", "").rstrip("/")
    cid = current_app.config.get("SSO_CLIENT_ID", "")
    sec = current_app.config.get("SSO_CLIENT_SECRET", "")
    if not (base and cid and sec):
        current_app.logger.error("SSO config missing (BASE_URL/CLIENT_ID/CLIENT_SECRET)")
        return None
    try:
        r = requests.get(
            f"{base}/api/auth/me/service",
            headers={
                "Authorization": f"Bearer {token}",
                "X-SSO-Client-Id": cid,
                "X-SSO-Client-Secret": sec,
            },
            timeout=10,
            verify=True,
        )
        if r.status_code == 200:
            return r.json()
        current_app.logger.warning("SSO validate failed: %s %s", r.status_code, r.text[:200])
        return None
    except requests.RequestException as e:
        current_app.logger.error("SSO validate error: %s", e)
        return None


def initiate_sso_login(next_url: str, state: str) -> str:
    base = current_app.config.get("SSO_BASE_URL", "").rstrip("/")
    cb = current_app.config.get("SSO_CALLBACK_URL", "")
    return f"{base}/login?next={cb}&state={state}"


# ---------- per-request loader ----------

def _upsert_local_user(blob: dict) -> None:
    """Make sure a local ``users`` row exists for the SSO caller (used by
    OrgMembership + the create-su CLI; keeps the local user table populated)."""
    guid = blob.get("user_guid")
    if not guid:
        return
    u = User.query.filter_by(guid=guid).first()
    if not u:
        u = User(
            guid=guid,
            username=blob.get("email") or guid,
            is_admin=bool(blob.get("is_su_admin")),
            is_su=bool(blob.get("is_su_admin")),
        )
        db.session.add(u)
        db.session.commit()


def _public_path(path: str) -> bool:
    return (
        path.startswith("/auth/")
        or path == "/healthz"
        or path == "/metadata"
        or path.startswith("/static/")
    )


# Service-key auth: EMPTY as of #729. No sibling service calls dashboard.
#
# Two identities lived here and both are gone:
#   monitor.pdhc — removed by #727. Never a service: a synthetic service-key
#     identity created 2026-04-28 so this repo's Playwright, perf and chaos
#     suites could bypass SSO (plans/*_2026-04-28.md), with no repo, container
#     or port. The e2e/ suite still authenticates as it and now 403s; it has not
#     been run since 2026-04-29 and has never produced a report.
#   gateway.pdhc — removed by #729, as dead weight. It joined for #291 so its
#     /api/v1/observations proxy could land here instead of cdr1; #540 repointed
#     that proxy to analyse.pdhc. Verified 2026-10-01 against the live gateway
#     container: ANALYSE_BASE_URL is :9110 (analyse) and there is no DASHBOARD*
#     variable at all. Nothing calls dashboard service-to-service.
#
# An EMPTY dict means _service_key_outcome returns False for any X-Source-Service
# header, so every service-key attempt is 403 before a route is reached. That is
# the intent: this service is superseded by #462 and should not grow a new
# machine caller without a deliberate decision.
#
# If one is ever added, note that the gate below now applies to it (#729) — the
# service-key branch of install_request_loader used to return BEFORE
# _dashboard_access_allowed, so a service-key caller skipped the care-delivery /
# analysis-phase gate entirely and could address the clinical paths. Keep the
# gate call there; an empty dict is a fact about today, not a defence.
KNOWN_SERVICES: dict[str, str] = {}


#: #1056 (record.pdhc stage 4, plan D7): a service that asks dashboard ON
#: BEHALF OF a professional, i.e. presents BOTH its own key AND that person's
#: SSO bearer. The person's bearer is re-validated with sso like a session's,
#: so the route runs under the professional's own blob: the same front-door
#: gate, the same patient gate and Rule 24 scoping as when they open the
#: dashboard themselves, and their bearer is what reaches request.pdhc for the
#: CarePlans (request.pdhc has no door for a service key at all, which is why
#: a plain service-key caller could not judge a limit).
#:
#: Deliberately NOT KNOWN_SERVICES: that dict mints an organisation-blind
#: service blob, and a key alone admits nobody here. Confined to GET under the
#: listed path prefix. source -> (config var holding the key, path prefixes).
#:
#: #1064: record.pdhc also reads the JOURNAL here (its extract and EEHRxF
#: exports, after the journal moved): /api/v1/journal/ and
#: /api/v1/patient-extract/, GET only, same key + the person's bearer. Every
#: route there applies the journal's D9 gate and spärr as that person.
#: The original `/dashboard/record/` prefix (the #1056 limit door for record's
#: worklist) was removed in #1064 step 6 (B12): the worklist lives here and
#: calls app/dashboard/limit_verdict.observation_limit in process.
ON_BEHALF_SERVICES: dict[str, tuple[str, tuple[str, ...]]] = {
    "record.pdhc": ("RECORD_DASHBOARD_KEY", ("/api/v1/journal/",
                                             "/api/v1/patient-extract/")),
}


def _on_behalf_outcome(app):
    """None (not an on-behalf caller), False (refused) or the bearer."""
    source = request.headers.get("X-Source-Service", "").strip()
    if source not in ON_BEHALF_SERVICES:
        return None
    cfg_var, prefixes = ON_BEHALF_SERVICES[source]
    expected = str(app.config.get(cfg_var) or "").strip()
    key = request.headers.get("X-Service-Key", "").strip()
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    # bytes, not str: compare_digest raises TypeError on a non-ASCII str,
    # which would turn a junk header into a 500 instead of a refusal.
    if not expected or not token or not hmac.compare_digest(
            key.encode("utf-8"), expected.encode("utf-8")):
        return False
    if request.method != "GET" or not request.path.startswith(prefixes):
        return False
    g.source_service = source
    return token


def _service_key_outcome(app):
    """None / True / False — same shape as cdr.pdhc's _service_key_outcome."""
    source = request.headers.get("X-Source-Service", "").strip()
    key = request.headers.get("X-Service-Key", "").strip()
    if not source and not key:
        return None
    if not source or not key:
        return False
    cfg_var = KNOWN_SERVICES.get(source)
    if not cfg_var:
        return False
    expected = app.config.get(cfg_var, "")
    if not expected or key != expected:
        return False
    g.source_service = source
    return True


def _service_blob(source_service: str) -> dict:
    """Machine identity for service-key callers (M0 #415).

    Pre-reform this was a synthetic SU blob with roles=[nurse, researcher,
    admin] so any route would pass — a stopgap the reform removes. Service
    callers now carry NO clinical roles and NO admin bit: they can only
    reach the analyse-layer service endpoints, which gate on
    ``service_source`` explicitly (observations_search / stats / canonical,
    #291/#292). Clinical UI routes (nurse/researcher/admin guards) require
    a real operator session with affiliations[]."""
    return {
        "user_guid": f"00000000-0000-0000-0000-service-{source_service[:8]}",
        "email": f"service:{source_service}",
        "display_name": f"service:{source_service}",
        "user_type": "service",
        "is_su_admin": False,
        "session_phases": ["analysis"],
        "organization_ids": [],
        "affiliations": [],
        "service_source": source_service,
    }


def install_request_loader(app):
    """Install a single before_request that resolves the current user."""

    @app.before_request
    def _loader():  # noqa: ANN202
        if _public_path(request.path):
            return None
        ob = _on_behalf_outcome(app)
        if ob is not None:
            from flask import jsonify
            if ob is False:
                return jsonify({"error": "Invalid service credentials"}), 403
            blob = validate_sso_token(ob)
            if not blob:
                return jsonify({"error": "unauthenticated"}), 401
            if blob.get("must_change_password"):
                return jsonify({"error": "must_change_password"}), 403
            if not _dashboard_access_allowed(request.path, blob):
                return jsonify({"error": "forbidden"}), 403
            g.access_blob = blob
            g.current_user = _blob_to_user(blob)
            # The professional's own bearer, for the calls this request makes
            # on their behalf (request_client.build_client). Never the session.
            g.forwarded_bearer = ob
            return None
        sk = _service_key_outcome(app)
        if sk is True:
            blob = _service_blob(g.source_service)
            # #729: this branch used to return here, BEFORE the gate below, so a
            # service-key caller skipped _dashboard_access_allowed entirely and
            # could address every clinical path an SSO caller without a care
            # relationship is 403'd out of. The service blob carries no
            # affiliations and no orgs, so org scoping (Rule 24) should have
            # emptied each read — relying on that is the second line of defence
            # doing the first line's job, and ips's block filter failed open
            # once already (e7e81a1).
            if not _dashboard_access_allowed(request.path, blob):
                abort(403)
            g.access_blob = blob
            g.current_user = _blob_to_user(blob)
            return None
        if sk is False:
            from flask import jsonify
            return jsonify({"error": "Invalid service credentials"}), 403
        mode = app.config.get("AUTH_MODE", "off")
        if mode == "off":
            g.access_blob = _DEV_BLOB
            g.current_user = _blob_to_user(_DEV_BLOB)
            return None
        # sso — always re-validate the bearer with sso.pdhc so that a
        # logout on the SSO side immediately invalidates this dashboard
        # session too. (Caching the blob locally would let users stay
        # logged in here after revoking their token there.)
        token = session.get("sso_token")
        if not token:
            session["sso_next"] = request.url
            return redirect(url_for("auth.login"))
        blob = validate_sso_token(token)
        if not blob:
            session.clear()
            session["sso_next"] = request.url
            return redirect(url_for("auth.login"))
        session["access_blob"] = blob
        # Ticket #51 / SSO #43: forced password reset — bounce to SSO's
        # change-password page until SSO clears the flag on the next blob.
        if blob.get("must_change_password"):
            base = app.config.get("SSO_BASE_URL", "").rstrip("/")
            return redirect(f"{base}/change-password")
        if not _dashboard_access_allowed(request.path, blob):
            abort(403)
        g.access_blob = blob
        g.current_user = _blob_to_user(blob)
        return None


# ---------- org scoping (Rule 24) ----------

def org_guids_for(user) -> list[str]:
    if getattr(user, "is_admin", False):
        return []  # empty = no restriction
    return list(getattr(user, "org_ids", []) or [])


# (scope_to_user_orgs was removed with the ObservationCache surface — #471.
# CDR1 reads are org-scoped on the CDR side via X-Org-Guids; the dashboard
# derives that list with org_guids_for(user).)


# back-compat shim used by existing routes; before_request already loaded
def load_user():  # noqa: D401
    """No-op kept for back-compat with existing route imports."""
    return None


# ---------- CLI: bootstrap SU (Rule 23) ----------

def register_cli(app):
    @app.cli.command("create-su")
    @click.option("--username", required=True)
    @click.option("--password", required=True)
    def create_su(username, password):
        existing = User.query.filter_by(username=username).first()
        if existing:
            existing.is_su = True
            existing.is_admin = True
            existing.password_hash = _hash(password)
        else:
            db.session.add(User(
                username=username,
                password_hash=_hash(password),
                is_su=True, is_admin=True,
            ))
        db.session.commit()
        click.echo(f"SU {username} ready")
