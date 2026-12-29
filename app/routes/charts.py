"""Clinical per-patient charts view + JSON proxies (#464 D2 + #466 D4).

The patient page is a shell; the browser fetches parameters + series from
these dashboard endpoints, which in turn read CDR1 under the care-delivery
basis (Cdr1Client) and apply spärr on this side (operator #469 Q1). The
browser never talks to CDR1 directly (no service key in the browser).

Routes (all care-delivery gated — /patient/* and /api/v1/patient/* are
clinical paths in app.auth):
  GET /patient/<guid>/charts               — the charting page shell
  GET /api/v1/patient/<guid>/parameters    — sorted concept list (dropdown)
  GET /api/v1/patient/<guid>/series         — points for chosen concepts/window
"""
from __future__ import annotations

from flask import (Blueprint, current_app, g, jsonify, redirect,
                   render_template, request)

from app.auth import org_guids_for
from app.services import admin_attest
from app.services.audit import audit_read
from app.services.csrf import csrf_valid
from app.services.cdr1_client import build_client
from app.services.ips_client import (
    is_configured as sparr_is_configured,
    get_active_blocks,
    blocked_clinic_ids,
    has_any_active_block,
    filter_blocked_points,
    concept_guid_from_canonical,
)


def _lift_exposure_audit(exposures):
    """Q4 (#472) audit detail: the lift reference for each exposure, aggregated
    by lift (blocked clinic + window). Reader + patient + role are already on
    the audit row; this adds *which* lift exposed *what*."""
    by_lift: dict = {}
    for p, lift in exposures:
        key = (lift.source_scope_id, lift.lift_from_date, lift.lift_until_date)
        e = by_lift.setdefault(key, {
            "blocked_clinic": lift.source_scope_id,
            "lift_kind": lift.lift_kind,
            "lift_from_date": lift.lift_from_date,
            "lift_until_date": lift.lift_until_date,
            "exposed_concepts": set(),
            "exposed_points": 0,
        })
        cg = concept_guid_from_canonical(p.get("code") or p.get("code_canonical"))
        if cg:
            e["exposed_concepts"].add(cg)
        e["exposed_points"] += 1
    return [{**v, "exposed_concepts": sorted(v["exposed_concepts"])}
            for v in by_lift.values()]

bp = Blueprint("charts", __name__)


def _scope():
    user = g.current_user
    return org_guids_for(user), bool(getattr(user, "is_admin", False))


def _admin_read_gate(is_admin):
    """Break-glass gate for admin-OVERRIDE reads (#575, re-homes #212).

    An admin operator's read bypasses org scoping (X-Is-Admin) and can see
    every patient. That override is break-glass: the operator must attest a
    reason, which the browser sends as ``X-Admin-Read-Reason``. Returns
    ``(reason, err)``: ``err`` is a 428 response tuple when the reason is
    missing (the JS prompts + retries); otherwise ``(reason, None)`` with the
    audit event flagged (event_type=admin_override, justification recorded —
    the audit columns already exist from #212). Non-admins: ``(None, None)``.
    """
    if not is_admin:
        return None, None
    # Attest once per session: the reason is set via POST /admin-read-attest
    # (from the picker form or the charts JS prompt) and kept in the session
    # for ADMIN_READ_REASON_TTL_SECONDS (B-10: 30 min by default; an expired
    # reason is removed and must be attested again). A per-request
    # X-Admin-Read-Reason header is also honoured (API callers).
    reason = (request.headers.get("X-Admin-Read-Reason") or "").strip() \
        or admin_attest.session_reason()
    if not reason:
        g._audit_event_type = "admin_override_required"
        return None, (jsonify(
            error="admin-override read requires an attestation reason",
            code="ADMIN_READ_REASON_REQUIRED"), 428)
    g._audit_event_type = "admin_override"
    g._audit_admin_justification = reason
    return reason, None


@bp.post("/admin-read-attest")
@audit_read
def admin_read_attest():
    """Record the operator's break-glass attestation reason for this session
    (#575). Admin-override reads then carry it for
    ADMIN_READ_REASON_TTL_SECONDS (B-10, default 30 minutes).

    B-10: the POST needs the session's CSRF token (form field ``csrf_token``
    or header ``X-CSRF-Token``, app/services/csrf.py); without it the
    attestation is refused with 400 and nothing is stored. The audit row for
    a stored attestation is fail-closed (app/services/audit.py): if it cannot
    be written the attestation is withdrawn and the answer is 503."""
    _, is_admin = _scope()
    g._audit_n_rows = 0
    if not is_admin:
        return jsonify(error="not an admin operator"), 403
    if not csrf_valid():
        g._audit_payload_snapshot = {"outcome": "csrf_refused"}
        return jsonify(error="missing or invalid CSRF token",
                       code="CSRF_INVALID"), 400
    reason = ""
    if request.is_json:
        reason = ((request.get_json(silent=True) or {}).get("reason") or "").strip()
    reason = reason or (request.form.get("reason") or "").strip()
    if not reason:
        return jsonify(error="reason is required"), 400
    admin_attest.remember(reason)
    g._audit_event_type = "admin_override"
    g._audit_admin_justification = reason
    # DEBT-38: same-origin relative paths only (no open redirect).
    from app.services.safe_redirect import is_safe_next
    nxt = request.form.get("next")
    if is_safe_next(nxt):
        return redirect(nxt)
    return jsonify(ok=True)


@bp.get("/patient/<guid>/charts")
@audit_read
def charts_page(guid):
    # Shell only; the data endpoints below are each audited on fetch.
    g._audit_n_rows = 0
    # #1050 v2: this patient is now open in this session, so "Bjud in till
    # patientappen" may be made for it (routes/invite.py).
    from app.auth import has_invite_page_access
    from app.routes.invite import remember_opened_patient
    from app.routes.loggkontroll import record_link as _record_link
    from app.routes.loggkontroll import shows_link as _shows_log_link
    remember_opened_patient(guid)
    blocks = get_active_blocks(guid)
    return render_template(
        "charts.html",
        patient_guid=guid,
        can_invite=has_invite_page_access(getattr(g, "access_blob", None)),
        # #1045 loggkontroll
        can_review_log=_shows_log_link(getattr(g, "access_blob", None)),
        # #1059 the journal and its PDF extract in record.pdhc
        record_url=_record_link(getattr(g, "access_blob", None), guid),
        has_blocked_sources=has_any_active_block(blocks),
        # #827 — `has_blocked_sources` is False both when the patient has
        # no block AND when we could not ask ips at all, and for five
        # months production was the second case. A page that cannot ask
        # must not imply there is nothing to hide.
        sparr_checked=sparr_is_configured(),
        cdr1_configured=bool(build_client().base_url),
    )


@bp.get("/api/v1/patient/<guid>/parameters")
@audit_read
def parameters(guid):
    orgs, is_admin = _scope()
    reason, err = _admin_read_gate(is_admin)
    if err:
        return err
    params = build_client().patient_summary(
        guid, orgs, is_admin=is_admin, reason=reason)
    g._audit_n_rows = len(params)
    return jsonify(patient_guid=guid, parameters=params)


@bp.get("/api/v1/patient/<guid>/series")
@audit_read
def series(guid):
    orgs, is_admin = _scope()
    reason, err = _admin_read_gate(is_admin)
    if err:
        return err
    codes = [c for c in request.args.getlist("code") if c]
    frm = request.args.get("from")
    to = request.args.get("to")
    pts = build_client().patient_series(
        guid, codes, frm, to, orgs, is_admin=is_admin, reason=reason,
    )
    # Spärr (operator #469 Q1): drop points from clinics the patient has
    # blocked. Two modes:
    #  - default (SPARR_LIFT_ENABLED off): COARSE org-level hide — drop every
    #    point from a blocked clinic (safe, over-hides).
    #  - SPARR_LIFT_ENABLED (#471.4, DPO-approved #472): apply the
    #    indispensable-care LIFT — a blocked point is exposed iff an active
    #    indispensable_care lift on its clinic covers its concept (parsed from
    #    code_canonical) AND its date; non-parseable code stays hidden. Each
    #    read that exposes lifted data is specially audited (Q4).
    # FAIL CLOSED (2026-11-25): a spärr question that cannot be answered
    # refuses the points (503) instead of showing them all.
    blocks = get_active_blocks(guid, strict=True)
    blocked = blocked_clinic_ids(blocks)
    if blocked:
        if current_app.config.get("SPARR_LIFT_ENABLED"):
            pts, exposures = filter_blocked_points(pts, blocks)
            if exposures:
                g._audit_event_type = "sparr_lift_exposure"
                g._audit_payload_snapshot = {
                    "sparr_lift": _lift_exposure_audit(exposures),
                }
        else:
            pts = [p for p in pts if p.get("org_guid") not in blocked]
    g._audit_n_rows = len(pts)
    return jsonify(
        patient_guid=guid, points=pts,
        has_blocked_sources=has_any_active_block(blocks),
        # #827 — `has_blocked_sources` is False both when the patient has
        # no block AND when we could not ask ips at all, and for five
        # months production was the second case. A page that cannot ask
        # must not imply there is nothing to hide.
        sparr_checked=sparr_is_configured(),
    )
