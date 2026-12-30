import os
import logging
from datetime import datetime, timezone
from flask import Flask, jsonify
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_migrate import Migrate
from app.models import db
from app.eps_env import eps_env


def _results_dir():
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ_results")
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "results", ts))
    os.makedirs(root, exist_ok=True)
    return root


# DEBT-37 / INV-04: values that must never reach a real deployment.
_PLACEHOLDER_SECRETS = frozenset({
    "", "dev", "change-me", "changeme", "change_me", "secret", "secret-key",
    "replace-me", "replaceme", "please-change", "test", "xxx",
})


class InsecureConfigError(RuntimeError):
    """create_app refuses to boot a fail-open configuration (INV-04)."""


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _is_dev_or_test(app) -> bool:
    return (bool(app.config.get("TESTING"))
            or _truthy(os.environ.get("TESTING"))
            or (os.environ.get("DASHBOARD_ENV") or "").strip().lower() == "development")


def _enforce_boot_guards(app) -> None:
    """Fail CLOSED at boot (INV-04): outside testing/development, refuse
    AUTH_MODE=off, an empty/placeholder SECRET_KEY, and an empty or SQLite
    DATABASE_URL. Development opts out with DASHBOARD_ENV=development; tests
    with TESTING=True (config or environment)."""
    if _is_dev_or_test(app):
        if not app.config.get("SECRET_KEY"):
            app.config["SECRET_KEY"] = "dev"  # noqa: S105 - dev/test only, never prod
        return
    problems = []
    if (app.config.get("AUTH_MODE") or "").strip().lower() != "sso":
        problems.append("AUTH_MODE must be 'sso'")
    if (app.config.get("SECRET_KEY") or "").strip().lower() in _PLACEHOLDER_SECRETS:
        problems.append("SECRET_KEY is empty or a placeholder")
    db_url = (app.config.get("DATABASE_URL") or "").strip().lower()
    if not db_url or db_url.startswith("sqlite"):
        problems.append("DATABASE_URL is empty or SQLite")
    if problems:
        # Name the variables, never their values.
        raise InsecureConfigError(
            "refusing to start (INV-04): " + "; ".join(problems)
            + ". Set DASHBOARD_ENV=development for local development.")


def create_app(config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", ""),
        DATABASE_URL=os.environ.get("DATABASE_URL", ""),
        # INV-04: default to SSO; "off" must be asked for (dev/test only).
        AUTH_MODE=os.environ.get("AUTH_MODE", "sso"),
        GATEWAY_BASE_URL=os.environ.get("GATEWAY_BASE_URL", ""),
        # #471.4 (DPO-approved #472): apply the indispensable-care spärr LIFT
        # on CDR1 series reads (expose lift-covered concepts despite a block).
        # Default OFF = safe coarse over-hiding; flip on to activate deliberately.
        SPARR_LIFT_ENABLED=os.environ.get(
            "SPARR_LIFT_ENABLED", "").strip().lower() in ("1", "true", "yes"),
    )
    if config:
        app.config.update(config)
    _enforce_boot_guards(app)
    # nginx terminates TLS and proxies to gunicorn: trust exactly one hop of
    # X-Forwarded-For/-Proto/-Host so url_for(_external=True), request.scheme
    # and request.remote_addr reflect the client, not the proxy.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.config["SQLALCHEMY_DATABASE_URI"] = app.config.get("DATABASE_URL") or "sqlite:///:memory:"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    # ---- #816: session cookie hardening ------------------------------
    # This cookie carries the SSO token, the access blob and
    # `admin_read_reason` — the break-glass attestation from #575/#212. nginx
    # terminates TLS and proxies plain HTTP to gunicorn, so Flask sees an http
    # request and cannot infer Secure; it has to be set deliberately. The
    # vhost's `return 301 https://` does not close the gap — a browser holding
    # a non-Secure cookie attaches it to the cleartext request and only THEN
    # gets the redirect. HSTS prevents that first request and is absent from
    # dashboard.pdhc.se.conf (operator-only, #816 Part B).
    #
    # Read AFTER the `config` override above, so a test passing AUTH_MODE in
    # the mapping gets a consistent answer.
    #
    # SESSION_COOKIE_SECURE in the environment overrides it, for debugging a
    # logged-in page on 127.0.0.1:9027 through an ssh forward, which is plain
    # HTTP. An EMPTY value counts as unset, not false.
    _cookie_secure = os.environ.get("SESSION_COOKIE_SECURE", "").strip()
    app.config["SESSION_COOKIE_SECURE"] = (
        _cookie_secure.lower() in ("1", "true", "yes") if _cookie_secure
        else app.config.get("AUTH_MODE", "off") != "off")
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    # 'Lax', NOT 'Strict', and load-bearing: SSO login finishes with a
    # top-level GET redirect from sso.pdhc.se back to this service's
    # callback. Lax sends the cookie on a top-level navigation; Strict
    # withholds it and breaks login with no error anyone can read.
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config.setdefault("SSO_BASE_URL", os.environ.get("SSO_BASE_URL", ""))
    app.config.setdefault("SSO_CLIENT_ID", os.environ.get("SSO_CLIENT_ID", ""))
    app.config.setdefault("SSO_CLIENT_SECRET", os.environ.get("SSO_CLIENT_SECRET", ""))
    app.config.setdefault("SSO_CALLBACK_URL", os.environ.get("SSO_CALLBACK_URL", ""))
    # MONITOR_PDHC_SERVICE_KEY was read here until #727 removed that identity
    # (a test harness, not a service). Nothing reads it now, so the variable is
    # inert wherever it is still set in the environment.
    # GATEWAY_PDHC_SERVICE_KEY was read here for #291, when gateway's
    # /api/v1/observations proxy landed on dashboard. #540 repointed that proxy
    # to analyse.pdhc, and #729 removed the identity, so nothing reads this
    # variable now; it is inert wherever it is still set.
    # CDR endpoints + outbound key (used by analyse/federation.py).
    # Env shape is a comma-separated URL list (e.g. "https://cdr2.pdhc.se,
    # https://cdr3.pdhc.se,..."). The federation expects dicts with
    # cdr_id + base_url, so parse the cdr<N> shortname out of each
    # hostname here once at app boot.
    import re as _re
    _eps: list[dict] = []
    for raw in (os.environ.get("CDR_ENDPOINTS", "") or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        # Accept two forms:
        #   1. plain URL — e.g. "https://cdr2.pdhc.se" — cdr_id pulled
        #      from the cdrN.pdhc.se hostname.
        #   2. "<id>=<url>" — e.g. "cdr2=http://127.0.0.1:9146" —
        #      explicit id. Used for loopback / internal URLs that
        #      don't have a cdrN.pdhc.se hostname (avoids hairpin NAT
        #      and the resulting fanout 499s when dashboard's
        #      gunicorn worker calls the public hostnames back into
        #      itself).
        if "=" in raw and not raw.startswith("http"):
            cdr_id, _, url = raw.partition("=")
            cdr_id = cdr_id.strip()
            url = url.strip().rstrip("/")
        else:
            url = raw.rstrip("/")
            m = _re.search(r"cdr(\d+)\.pdhc\.se", url)
            cdr_id = f"cdr{m.group(1)}" if m else url
        if not url or not cdr_id:
            continue
        _eps.append({"cdr_id": cdr_id, "base_url": url})
    app.config.setdefault("CDR_ENDPOINTS", _eps)
    app.config.setdefault(
        "DASHBOARD_PDHC_SERVICE_KEY",
        os.environ.get("DASHBOARD_PDHC_SERVICE_KEY", ""),
    )
    # #465 / #462 D2-D3 — CDR1 (production CDR) base URL for the clinical
    # patient picker + per-patient reads. Distinct from CDR_ENDPOINTS
    # (the CDR2-6 analyse federation). Care-delivery reads only.
    app.config.setdefault(
        "CDR1_BASE_URL",
        os.environ.get("CDR1_BASE_URL", ""),
    )
    # #827 — ips.pdhc, for the spärr (PatientBlock) lookup behind every
    # care-delivery chart and behind the PDL Ch 4 §4 ¶3 banner. This was
    # read from `os.environ` inside `IpsClient.__init__` but never loaded
    # HERE, so `ips_client.is_configured()` — which asks the config — kept
    # answering "not configured" even with the variable set. Exactly the
    # cdr_6 defect in #783's sibling smoke: one resolution path for the
    # client, a different one for the question "can we ask at all?".
    #
    # #1019 (epic #1015): ips.pdhc is becoming eps.pdhc. EPS_BASE_URL is read
    # first and the deprecated IPS_BASE_URL only when it is blank; both unset
    # is "" exactly as before. The CONFIG key keeps its old name, so every
    # caller of `current_app.config["IPS_BASE_URL"]` is unchanged.
    app.config.setdefault(
        "IPS_BASE_URL",
        eps_env("BASE_URL", ""),
    )
    # Operator 2026-12-02: browser LINKS (not API bases) for the card's
    # "Ändra" -> eps's edit page and back to this dashboard. Public names,
    # not secrets, so they default here rather than needing an .env line.
    app.config.setdefault("EPS_PUBLIC_URL",
                          os.environ.get("EPS_PUBLIC_URL") or "https://eps.pdhc.se")
    app.config.setdefault("DASHBOARD_PUBLIC_URL",
                          os.environ.get("DASHBOARD_PUBLIC_URL") or "https://dashboard.pdhc.se")
    # 2026-11-25: eps key scoped `blocks:read`, used ONLY for the spärr read
    # (ips_client.fetch_active_blocks). Unset = the read goes out with the
    # user's bearer as before, which eps refuses for anyone without an eps
    # account; the data views then answer 503 rather than show everything.
    app.config.setdefault("EPS_BLOCKS_API_KEY", os.environ.get("EPS_BLOCKS_API_KEY", ""))

    from app.services.ips_client import IpsUnreachable as _IpsUnreachable

    @app.errorhandler(_IpsUnreachable)
    def _sparr_undetermined(exc):
        # Fail closed: no spärr answer, no clinical points.
        current_app_logger = app.logger
        current_app_logger.warning("sparr undetermined, refusing: %s", exc)
        from flask import jsonify as _j
        return _j(error="sparr_undetermined",
                  message="Spärrkontrollen kunde inte göras, så inga värden visas. Försök igen om en stund."), 503
    # #982 — the same shape as the #827 comment above, on three more
    # variables. The patient dashboard's clients for plan.pdhc,
    # request.pdhc and icd11.pdhc each resolve config-then-environment, so
    # they WORK from `env_file` alone — but `is_configured()` asks the
    # config, and a key loaded nowhere makes the client and the question
    # disagree forever. That is not a hypothetical here: it is written down
    # four lines up, about ips, where it already happened.
    #
    # Cross-service base URLs are the PUBLIC subdomain (#830). icd11.pdhc has
    # a live vhost and answers 302; unlike termbank and cdr_6 it is not one of
    # §7's deliberate loopback exceptions.
    # Nurse AGP: which Observation codes count as CGM (comma-separated
    # system|code). Unset = the defaults in routes/nurse.py.
    app.config.setdefault("NURSE_CGM_CODES", os.environ.get("NURSE_CGM_CODES", ""))
    for _key in ("PLAN_BASE_URL", "REQUEST_BASE_URL", "ICD11_BASE_URL"):
        app.config.setdefault(_key, os.environ.get(_key, ""))
    # #1045 loggkontroll: which affiliation roles may review a patient's
    # access log besides an SU (unset = SU only, the safe default: an
    # operator decision), and the working day for "utanför arbetstid".
    for _key in ("LOGGKONTROLL_ROLES", "LOGGKONTROLL_WORKDAY"):
        app.config.setdefault(_key, os.environ.get(_key, ""))
    # #1059: the patient views link to the journal and its PDF extract in
    # record.pdhc. This is a LINK for the browser, not a call this service
    # makes, so the public name is the right default; RECORD_URL="" hides it.
    app.config.setdefault("RECORD_URL", os.environ.get("RECORD_URL", "https://record.pdhc.se"))
    # #1058: the base URL dashboard CALLS record.pdhc on (loggkontroll reads
    # record's read log and the patient's disclosures with the person's own
    # bearer). Unlike RECORD_URL this is a call, so there is NO default:
    # unset reads as unset and loggkontroll names record as not configured
    # (#833). The operator sets https://record.pdhc.se (rc11).
    app.config.setdefault("RECORD_BASE_URL", (os.environ.get("RECORD_BASE_URL") or "").strip())
    # #1056: the key record.pdhc presents when it asks for a limit verdict ON
    # BEHALF OF a professional (app/auth.ON_BEHALF_SERVICES). Unset = that
    # door admits nobody; record then shows "gränskontroll ej tillgänglig".
    app.config.setdefault("RECORD_DASHBOARD_KEY",
                          (os.environ.get("RECORD_DASHBOARD_KEY") or "").strip())
    # #1064: the journal moved here from record.pdhc. Its WRITE key on cdr1's
    # /api/v1/record door — its own key, never DASHBOARD_PDHC_SERVICE_KEY, so
    # a leaked read key cannot write (operator script rc15, step 2). Unset =
    # every journal write refuses BY NAME (app/journal/cdr.NotConfigured).
    app.config.setdefault("DASHBOARD_JOURNAL_WRITE_KEY",
                          (os.environ.get("DASHBOARD_JOURNAL_WRITE_KEY") or "").strip())
    # feed events read per worklist load (the cron run takes --batch). 200 in
    # code; no .env line needed.
    app.config.setdefault("VIDIMERING_SYNC_BATCH",
                          int(os.environ.get("VIDIMERING_SYNC_BATCH") or 200))
    # #974 (Phase 6 step 22) — the SYNTHETIC fixture layer, for tests, the
    # e2e run and local development. Opt-in only, and `install` RAISES unless
    # AUTH_MODE=off, so fixture data can never be served behind a real login.
    for _key in ("DASHBOARD_FIXTURES", "DASHBOARD_FIXTURES_FAIL",
                 "DASHBOARD_FIXTURES_ANCHOR"):
        app.config.setdefault(_key, os.environ.get(_key, ""))
    from app.dashboard.fixtures import maybe_install
    maybe_install(app)
    db.init_app(app)
    Migrate(app, db, directory=os.path.join(os.path.dirname(__file__), "migrations"))

    from app.auth import register_cli, install_request_loader
    register_cli(app)
    install_request_loader(app)

    from app.routes.views import bp as views_bp
    from app.routes.api import register_metadata
    from app.routes.auth import bp as auth_bp
    from app.routes.nurse import bp as nurse_bp
    from app.routes.workspace import bp as workspace_bp
    # #467 / #462 D5 — user-private reusable dashboard design templates.
    from app.routes.designs import bp as designs_bp
    # #465 / #462 D3 — clinical patient picker (org-affiliation scoped, CDR1).
    from app.routes.picker import bp as picker_bp
    # #464 D2 + #466 D4 — per-patient CDR1 charts view + JSON proxies.
    from app.routes.charts import bp as charts_bp
    from app.routes.dashboard import bp as dashboard_bp
    # #543 — the group/population "analyse-engine" half (researcher +
    # /api/cohort, plus the analyse-layer observations_search / stats /
    # canonical / openehr blueprints) was extracted into the separate
    # analyse.pdhc service. Only the individual/point-of-care
    # surface remains here; the CDR2-5 federation still backs the nurse
    # single-patient views (app/analyse/federation.py + aggregations.py).
    app.register_blueprint(auth_bp)
    app.register_blueprint(views_bp)
    app.register_blueprint(nurse_bp)
    app.register_blueprint(workspace_bp)
    app.register_blueprint(designs_bp)
    app.register_blueprint(picker_bp)
    app.register_blueprint(charts_bp)
    app.register_blueprint(dashboard_bp)
    # T-0014 — Clinical Note: the list and the spontaneous note form.
    from app.routes.clinical_notes import bp as clinical_notes_bp
    app.register_blueprint(clinical_notes_bp)
    # #1044 — the queue "EPS att granska" (patient-reported EPS answers).
    from app.routes.eps_review import bp as eps_review_bp
    app.register_blueprint(eps_review_bp)
    # #1050 — "Bjud in patient": patients join the patient app by invitation.
    from app.routes.invite import bp as invite_bp
    app.register_blueprint(invite_bp)
    # #1045 — loggkontroll: who read or changed the open patient's data.
    from app.routes.loggkontroll import bp as loggkontroll_bp
    app.register_blueprint(loggkontroll_bp)
    # #1066 — "Dokument och utlämnanden": the open patient's record.pdhc
    # pages, and the menu's second row for the open patient.
    from app.routes.documents import bp as documents_bp
    app.register_blueprint(documents_bp)
    from app import patient_nav as _patient_nav
    app.context_processor(_patient_nav.context)
    register_metadata(app)

    # #1064 — the journal (moved from record.pdhc): pages, writes, the
    # vidimering worklist and the read API record.pdhc uses for disclosures.
    # Dormant until a journal_cutover row exists (app/journal/access.py).
    from app.journal import models as _journal_models  # noqa: F401 - tables + guards
    from app.routes.journal import bp as journal_bp
    from app.routes.journal_api import bp as journal_api_bp
    from app.routes.vidimering import bp as vidimering_bp
    from app.routes.vidimering import register_cli as register_vidimering_cli
    from app.journal.transfer import register_cli as register_transfer_cli
    app.register_blueprint(journal_bp)
    app.register_blueprint(journal_api_bp)
    app.register_blueprint(vidimering_bp)
    register_vidimering_cli(app)
    # #1065: functional addresses and the inbox (/journal/inkorg)
    from app.routes.inbox import bp as inbox_bp
    app.register_blueprint(inbox_bp)
    register_transfer_cli(app)
    from app.journal.service import local_input, sv_time
    from app.services.csrf import csrf_token as _csrf_token
    app.jinja_env.filters.setdefault("sv_time", sv_time)
    app.jinja_env.filters.setdefault("local_input", local_input)
    app.jinja_env.globals.setdefault("csrf_token", _csrf_token)

    # Audit view (#215). (The cache-scrub route + cache-sweep CLI were
    # removed with the ObservationCache surface — #471 item 1.)
    from app.routes.admin import bp as admin_bp
    app.register_blueprint(admin_bp)

    log_dir = _results_dir()
    handler = logging.FileHandler(os.path.join(log_dir, "app.log"))
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    app.logger.addHandler(handler)
    app.logger.setLevel(logging.INFO)

    @app.get("/healthz")
    def healthz():
        # CORS: allow www.pdhc.se/services.html to read this JSON cross-origin
        # so it can drive real status dots instead of no-cors opaque guesses
        # (ticket #70 / CLAUDE.md §10). Specific origin + Vary: Origin (not "*")
        # so any future Allow-Credentials stays spec-compliant.
        # Ticket #71: add real DB probe so the services.html DB dot reflects
        # reality. Canonical shape per CLAUDE.md §10: database:"connected"|
        # "unavailable" + HTTP 503 on degraded.
        try:
            db.session.execute(db.text("SELECT 1"))
            db_ok = True
        except Exception:
            db_ok = False
        status = "ok" if db_ok else "degraded"
        resp = jsonify(
            status=status,
            service="dashboard.pdhc",
            database="connected" if db_ok else "unavailable",
            auth_mode=app.config["AUTH_MODE"],
        )
        resp.headers["Access-Control-Allow-Origin"] = "https://www.pdhc.se"
        resp.headers["Access-Control-Allow-Methods"] = "GET"
        resp.headers["Vary"] = "Origin"
        resp.headers["Cache-Control"] = "no-store"
        return resp, 200 if db_ok else 503

    return app
