"""Client for ips.pdhc — fetch active spärr (PatientBlock) entries.

Ticket #205 / spärr Phase 2. Implements:

- ``IpsClient.fetch_active_blocks(patient_guid)`` — raw HTTP GET against
  ips.pdhc's ``/api/v1/patients/<guid>/blocks?active=true``.
- A small in-process TTL cache (30 s by default — legal-confirmed
  2026-06-04 as the acceptable staleness window).
- ``get_active_blocks(patient_guid, ...)`` — convenience that consults
  the cache first.
- ``invalidate(patient_guid)`` — entry point for the webhook subscriber
  in IPS Renov 6 / #202 to evict on-demand. Until #202 lands the cache
  is bounded by the 30 s TTL alone.

The block list lets the dashboard:
- drop CDR1 clinical points (``filter_blocked_points``) whose ``org_guid``
  matches an active block's ``source_scope_id`` (v1 scope is clinic, which
  lives in the same identifier domain as ``org_guid``).
- render the PDL Ch 4 § 4 ¶ 3 banner ("uppgift om att det finns
  spärrade uppgifter…") when the patient has any active block, even
  if every blocked row was already filtered by org membership.

No global state beyond the module-level cache: the cache is keyed on
patient guid alone (not user) because a block is patient-scoped — every
caller's filter is identical for a given patient.
"""
from __future__ import annotations

import re

import threading
import time
from dataclasses import dataclass
from typing import Iterable

import requests
from flask import current_app

from app.eps_env import eps_env


DEFAULT_TTL_SECONDS = 30  # legal 2026-06-04
DEFAULT_TIMEOUT = 4.0


class IpsUnreachable(Exception):
    """ips.pdhc could not answer a consent question on this attempt.

    Raised (never swallowed) by the analysis-filter path so research
    reads FAIL CLOSED: without ips's verdict the dashboard must not
    return patient data for secondary-use purposes (#415/#422). The
    block-fetch path keeps its historical fail-open-with-banner
    behaviour — blocks compose with org scoping, consent does not."""


class IpsNotConfigured(IpsUnreachable):
    """No eps base URL at all: a deployment gap, not an outage."""


class IpsRefused(Exception):
    """eps answered 401/403: it refused THIS reader. Not an outage, and not
    "no such patient" either, so the card says which."""

    def __init__(self, status: int):
        super().__init__(f"eps refused the read ({status})")
        self.status = status


#: The patient-card contract version this client renders (eps returns it).
PATIENTKORT_VERSION = 1


@dataclass(frozen=True)
class Block:
    """Subset of PatientBlock we care about for filtering + banner."""
    guid: str
    patient_guid: str
    source_scope_type: str  # 'clinic' | 'caregiver'
    source_scope_id: str
    is_active: bool
    lift_kind: str | None       # 'consent' | 'indispensable_care' | None
    lift_concept_guids: list | None
    lift_from_date: str | None  # ISO-8601 or None
    lift_until_date: str | None

    @classmethod
    def from_dict(cls, d: dict) -> "Block":
        return cls(
            guid=str(d.get("guid")),
            patient_guid=str(d.get("patient_guid")),
            source_scope_type=d.get("source_scope_type") or "clinic",
            source_scope_id=str(d.get("source_scope_id")),
            is_active=bool(d.get("is_active")),
            lift_kind=d.get("lift_kind"),
            lift_concept_guids=d.get("lift_concept_guids"),
            lift_from_date=d.get("lift_from_date"),
            lift_until_date=d.get("lift_until_date"),
        )


def resolve_base_url() -> str:
    """Where ips.pdhc is, by the ONE rule both callers must agree on.

    `IpsClient.__init__` resolved this from `os.environ` while
    `is_configured()` asked `current_app.config`, and nothing loaded the
    variable into the config — so setting `IPS_BASE_URL` made the client
    work and left `is_configured()` answering False forever (#827). Two
    resolution paths for one deployment fact is the defect; this is the
    single path. Config first (so a test or `create_app(config=...)` can
    override), environment second, and no exception outside a request
    context because the client is constructed there.
    """
    try:
        from_config = (current_app.config.get("IPS_BASE_URL") or "").strip()
    except RuntimeError:  # no application context
        from_config = ""
    # #1019: the environment half goes through the one EPS-first helper.
    return (from_config or eps_env("BASE_URL", "")).strip()


class IpsClient:
    """Thin wrapper around ips.pdhc's /api/v1/patients/<g>/blocks endpoint.

    Auth: forwards the caller's SSO bearer token. ips.pdhc validates it
    against sso.pdhc on every request. Service-key callers (sim,
    monitor) can pass ``service_key`` instead — ips.pdhc accepts either.
    """

    def __init__(
        self,
        token: str | None = None,
        service_key: str | None = None,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        blocks_key: str | None = None,
    ):
        self.token = token
        self.service_key = service_key
        # eps key scoped `blocks:read` (eps #1047). eps answers the user's
        # bearer only when the user also has an eps account, which almost no
        # professional has: the read was 401 and the views showed everything
        # (found 2026-11-25). The scoped key also gets the UNREDACTED list,
        # which the clinic filter needs (source_scope_id).
        self.blocks_key = blocks_key
        self.base_url = (base_url or resolve_base_url()).rstrip("/")
        self.timeout = timeout

    def _headers(self) -> dict:
        from app.services.session_headers import outbound_session_headers
        h = {"Accept": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self.service_key:
            h["X-Service-Key"] = self.service_key
        h.update(outbound_session_headers())
        return h

    def _blocks_headers(self) -> dict:
        if not self.blocks_key:
            return self._headers()
        from app.services.session_headers import outbound_session_headers
        h = {"Accept": "application/json", "Authorization": f"ApiKey {self.blocks_key}"}
        h.update(outbound_session_headers())
        return h

    def fetch_active_blocks(self, patient_guid: str, *, strict: bool = False) -> list[Block]:
        """`strict=True` (the patient dashboard, #974): a CONFIGURED ips that
        does not answer raises `IpsUnreachable` instead of returning "no
        blocks". The older views keep failing open as documented below; the
        dashboard's access layer was written to fail CLOSED here
        (`access.sparr_state` -> 503 undetermined) and never could, because
        this method swallowed the error. Found by the #974 resilience tests."""
        if not self.base_url:
            # An UNCONFIGURED ips used to return [] in silence, and an empty
            # block list means NOTHING IS HIDDEN and the PDL Ch 4 §4 ¶3 banner
            # never renders. Found 2026-10-15 by `deploy/smoke_siblings.py`
            # (#708): `IPS_BASE_URL` is not set in dashboard's production
            # environment, so every spärr lookup this service has ever made
            # has returned "no blocks" without asking anyone. **#827**
            # carries the operator's one-line .env fix (and the
            # current/.env -> shared/.env symlink, so it does not drift
            # again) plus repointing the banner onto `is_configured()`.
            #
            # Still [], because cdr1 applies `care_access_policy` itself on
            # the care-delivery read and raising here would take the whole
            # page down over a second layer. But LOUDLY, with a greppable
            # marker — the same shape request.pdhc uses for its own
            # fail-open (`SPARR_FAIL_OPEN`), so monitoring can alert on one
            # pattern across services.
            _log_unconfigured(patient_guid)
            return []
        url = f"{self.base_url}/api/v1/patients/{patient_guid}/blocks"
        try:
            r = requests.get(
                url, params={"active": "true"},
                headers=self._blocks_headers(), timeout=self.timeout,
            )
        except requests.RequestException as exc:
            if strict:
                raise IpsUnreachable(f"ips blocks: {type(exc).__name__}") from exc
            current_app.logger.warning(
                "ips block fetch failed for %s (network error) — "
                "falling back to empty list",
                patient_guid[:12] if patient_guid else "?",
            )
            return []
        if r.status_code == 404:
            return []
        if r.status_code >= 400:
            if strict:
                raise IpsUnreachable(f"ips blocks: status {r.status_code}")
            current_app.logger.warning(
                "ips block fetch failed for %s — status %s",
                patient_guid[:12] if patient_guid else "?", r.status_code,
            )
            return []
        payload = r.json() or {}
        raw = payload.get("blocks") or payload.get("entry") or []
        return [Block.from_dict(b) for b in raw if isinstance(b, dict)]

    def analysis_filter(
        self,
        patient_guids: list,
        purpose: str,
        research_project_guids: list | None = None,
    ) -> dict:
        """POST /api/v1/patients/analysis-filter (#415/#422) — ips is the
        single legal source of truth for ehds_opt_out /
        consented_research_projects / quality_registry_opt_out (D1 #404).

        Returns the verdict dict ``{"allowed": [...], "excluded":
        [{"patient_guid", "reason"}, ...]}``. Raises ``IpsUnreachable`` on
        any network error or non-200 so secondary-use reads fail closed.
        Never cached: consent revocation must bite immediately."""
        if not patient_guids:
            return {"allowed": [], "excluded": []}
        if not self.base_url:
            raise IpsUnreachable(
                "EPS_BASE_URL (or the deprecated IPS_BASE_URL) not configured")
        url = f"{self.base_url}/api/v1/patients/analysis-filter"
        try:
            r = requests.post(
                url,
                json={
                    "patient_guids": list(patient_guids),
                    "purpose": purpose,
                    "research_project_guids": list(research_project_guids or []),
                },
                headers=self._headers(),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise IpsUnreachable(f"analysis-filter network error: {e}") from e
        if r.status_code != 200:
            raise IpsUnreachable(f"analysis-filter returned {r.status_code}")
        body = r.json() or {}
        return {
            "allowed": list(body.get("allowed") or []),
            "excluded": list(body.get("excluded") or []),
        }


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


    def euips_summary(self, patient_guid: str) -> dict | None:
        """The patient's LIVE euIPS summary from ips.pdhc (#980).

        `GET /api/v1/patients/<guid>/euips-summary`: every section's status
        AND its entries, computed from the patient's stored resources on each
        call — not the frozen snapshot, which the operator declined.

        None means ips ANSWERED 404: the patient is unknown to ips, or outside
        this reader's scope — ips gives both the same body, deliberately, so
        the guid's existence is not confirmed. Every other failure raises
        `IpsUnreachable`, including ips's own 503 `scope_undetermined`: "could
        not check" must not reach the card as "nothing to show".
        """
        if not self.base_url:
            raise IpsUnreachable(
                "EPS_BASE_URL (or the deprecated IPS_BASE_URL) not "
                "configured — the summary is UNKNOWN, which "
                "is not the same as empty")
        try:
            r = requests.get(
                f"{self.base_url}/api/v1/patients/{patient_guid}/euips-summary",
                headers=self._headers(), timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise IpsUnreachable(f"euips-summary network error: {e}") from e
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise IpsUnreachable(f"euips-summary returned {r.status_code}")
        try:
            body = r.json()
        except ValueError as e:
            raise IpsUnreachable("euips-summary returned non-JSON") from e
        if not isinstance(body, dict) or not isinstance(body.get("sections"), list):
            raise IpsUnreachable("euips-summary returned no sections list")
        return body

    def sync_patient_reported(self, patient_guid: str) -> dict:
        """#1070: ask eps to bring this patient's ENDORSED answers onto the
        card now. `POST /api/v1/patients/<guid>/patient-reported/sync-from-cdr`
        with the person's bearer (the same headers as `patientkort`). The call
        carries no content: eps re-reads the CDR with its own key. Raises
        `IpsNotConfigured` / `IpsRefused` / `IpsUnreachable` like the card."""
        if not self.base_url:
            raise IpsNotConfigured(
                "EPS_BASE_URL (or the deprecated IPS_BASE_URL) not configured")
        try:
            r = requests.post(
                f"{self.base_url}/api/v1/patients/{patient_guid}"
                "/patient-reported/sync-from-cdr",
                headers=self._headers(), json={}, timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise IpsUnreachable(f"card sync network error: {type(e).__name__}") from e
        if r.status_code in (401, 403):
            raise IpsRefused(r.status_code)
        if r.status_code != 200:
            raise IpsUnreachable(f"card sync returned {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise IpsUnreachable("card sync returned non-JSON") from e

    def patientkort(self, patient_guid: str) -> dict | None:
        """The shared patient card's view-model from eps.

        `GET /api/v1/patients/<guid>/patientkort` -> `{"patientkort": pk,
        "version": 1}`. Gated by eps exactly as `/euips-summary` and called
        with the SAME headers (the person's bearer), so no new key or scope.

        None = eps answered 404 (unknown, or outside this reader's scope —
        eps deliberately gives both the same body). `IpsRefused` = 401/403.
        `IpsNotConfigured` = no base URL. Every other failure, including a
        contract version this client does not know, is `IpsUnreachable`.
        """
        if not self.base_url:
            raise IpsNotConfigured(
                "EPS_BASE_URL (or the deprecated IPS_BASE_URL) not configured")
        try:
            r = requests.get(
                f"{self.base_url}/api/v1/patients/{patient_guid}/patientkort",
                headers=self._headers(), timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise IpsUnreachable(f"patientkort network error: {type(e).__name__}") from e
        if r.status_code == 404:
            return None
        if r.status_code in (401, 403):
            raise IpsRefused(r.status_code)
        if r.status_code != 200:
            raise IpsUnreachable(f"patientkort returned {r.status_code}")
        try:
            body = r.json()
        except ValueError as e:
            raise IpsUnreachable("patientkort returned non-JSON") from e
        if not isinstance(body, dict) or not isinstance(body.get("patientkort"), dict):
            raise IpsUnreachable("patientkort returned no card")
        if body.get("version") != PATIENTKORT_VERSION:
            raise IpsUnreachable(
                f"patientkort version {body.get('version')!r} is not "
                f"{PATIENTKORT_VERSION}")
        return body["patientkort"]


class _BlockCache:
    """Per-process TTL cache of {patient_guid: (expires_at, [Block])}.

    Bounded by TTL; no eviction policy beyond expiry. Patient population
    in the dashboard is small (per-org), so the working set comfortably
    fits in memory. If that ever stops being true, swap for an LRU.

    Thread-safe — gunicorn workers each have their own copy; the cache
    is not shared across workers (each warms independently).
    """

    def __init__(self, ttl: float = DEFAULT_TTL_SECONDS):
        self.ttl = ttl
        self._lock = threading.Lock()
        self._data: dict[str, tuple[float, list[Block]]] = {}

    def get(self, patient_guid: str) -> list[Block] | None:
        with self._lock:
            entry = self._data.get(patient_guid)
        if not entry:
            return None
        expires_at, blocks = entry
        if time.monotonic() >= expires_at:
            return None
        return blocks

    def put(self, patient_guid: str, blocks: list[Block]) -> None:
        with self._lock:
            self._data[patient_guid] = (time.monotonic() + self.ttl, blocks)

    def invalidate(self, patient_guid: str | None = None) -> None:
        with self._lock:
            if patient_guid is None:
                self._data.clear()
            else:
                self._data.pop(patient_guid, None)


_cache = _BlockCache()


def invalidate(patient_guid: str | None = None) -> None:
    """Webhook entry point — clear the cache for a patient (or all).

    Called from the IPS Renov 6 / #202 webhook subscriber once that
    ships. Until then the cache is bounded by the 30 s TTL alone.
    """
    _cache.invalidate(patient_guid)


def get_active_blocks(
    patient_guid: str,
    *,
    client: IpsClient | None = None,
    use_cache: bool = True,
    strict: bool = False,
) -> list[Block]:
    """Return the patient's active blocks. Caches results for 30 s.
    `strict`: see `IpsClient.fetch_active_blocks`; a failure is never cached."""
    if not patient_guid:
        return []
    if use_cache:
        cached = _cache.get(patient_guid)
        if cached is not None:
            return cached
    client = client or _default_client()
    blocks = [b for b in (client.fetch_active_blocks(patient_guid, strict=True) if strict
                          else client.fetch_active_blocks(patient_guid)) if b.is_active]
    if use_cache:
        _cache.put(patient_guid, blocks)
    return blocks


#: Set once a missing `IPS_BASE_URL` has been reported, so a page rendering
#: fifty charts logs the problem once rather than fifty times. The condition
#: is a deployment fact, not a per-request one.
_UNCONFIGURED_REPORTED = False


def _log_unconfigured(patient_guid: str | None = None) -> None:
    global _UNCONFIGURED_REPORTED
    if _UNCONFIGURED_REPORTED:
        return
    _UNCONFIGURED_REPORTED = True
    try:
        current_app.logger.error(
            "SPARR_UNAVAILABLE EPS_BASE_URL (or the deprecated IPS_BASE_URL) "
            "is not configured, so every "
            "spärr lookup returns NO BLOCKS without asking ips: nothing is "
            "hidden by this service and the PDL Ch 4 §4 ¶3 banner cannot "
            "render. cdr1 still applies care_access_policy on the "
            "care-delivery read. (first seen for patient %s)",
            (patient_guid or "?")[:12])
    except RuntimeError:            # no application context
        pass


def is_configured() -> bool:
    """Can spärr be asked about at all?

    Separate from "are there any blocks", and the distinction is the point:
    `get_active_blocks` returns `[]` for both, so a caller that wants to say
    "no blocked records" rather than "we could not find out" has to ask this.
    """
    return bool(resolve_base_url())


def _default_client() -> IpsClient:
    """Build a client using the request-context SSO token.

    The service key is still sent, and it is NOT a fallback — #827.

    This docstring used to call it "fallback for service-to-service paths
    (sim refresh, monitor probes)", and all three parts of that were wrong:

    * ips's `require_auth` reads ONLY `Authorization` and accepts exactly
      `Bearer` / `ApiKey`. It IGNORES `X-Service-Key`, so the header can
      never authenticate a lookup here (#783 — three services made this
      same assumption independently).
    * `monitor.pdhc` was retired in #727 and authenticates nowhere.
    * there is no sim refresh in this service, and no session-less spärr
      caller of any kind: every caller of `get_active_blocks` is an HTTP
      route in `routes/nurse.py` or `routes/charts.py`, the only CLI
      command is `create-su`, and there is no scheduler. `KNOWN_SERVICES`
      is empty (#729), so no service identity can reach dashboard at all.

    So spärr lookups here are session-only, by construction rather than by
    intention — which is the answer to #827's open question "give dashboard
    an IPS_API_KEY or state that these paths are session-only". There is no
    path to give a credential to. The key stays on the request because
    `analysis_filter` sends it beside the operator's own bearer so ips
    audits the human and not the machine; it is decorative for the block
    read, and a reader should know that rather than infer a service path
    that does not exist.
    """
    from flask import session  # local import — module is import-time safe
    token = None
    try:
        token = session.get("sso_token")
    except RuntimeError:  # no request context
        token = None
    return IpsClient(
        token=token,
        service_key=current_app.config.get("DASHBOARD_PDHC_SERVICE_KEY") or None,
        base_url=current_app.config.get("IPS_BASE_URL") or None,
        blocks_key=current_app.config.get("EPS_BLOCKS_API_KEY") or None,
    )


# ---------------------------------------------------------------------------
# Filter helpers
# ---------------------------------------------------------------------------


def blocked_clinic_ids(blocks: Iterable[Block]) -> set[str]:
    """Return the set of clinic GUIDs whose data must be hidden.

    Caregiver-scope blocks are out of scope for v1 (IPS Renov 8 / #204);
    they are intentionally ignored here. The caregiver case will need
    a separate lookup table to resolve clinic→caregiver membership,
    which doesn't exist yet.
    """
    return {
        b.source_scope_id
        for b in blocks
        if b.is_active and b.source_scope_type == "clinic"
    }


# ---------------------------------------------------------------------------
# CDR1 dict-point variant (#471.4, DPO-approved #472)
# ---------------------------------------------------------------------------
# The CDR1 clinical read (routes/charts.py) yields dict points
# ``{code, at, value, unit, org_guid, ...}`` where ``code`` is the row's
# ``code_canonical`` (prod form ``urn:pdhc:concept/<guid>``), NOT a stored
# concept_guid. #472 Q1 approved deriving the concept identity by PARSING that
# URI as the basis for the indispensable-care lift filter. (The legacy
# ObservationCache row-object variant was removed in #471 as dead code;
# ``filter_blocked_points`` below is the sole live spärr filter.)

_CONCEPT_URI_PREFIX = "urn:pdhc:concept/"
_GUID_PAT = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_CONCEPT_URN_RE = re.compile(rf"^urn:pdhc:concept/({_GUID_PAT})$")
_CONCEPT_LEGACY_RE = re.compile(rf"^https?://[^/\s]+/api/v1/concepts/({_GUID_PAT})$")


def concept_guid_from_canonical(code_canonical):
    """The plan.pdhc Concept GUID in a CDR ``code_canonical``, lower-case, or None.

    #942: plan.pdhc OWNS this format (plan.pdhc/planp/app/concept_urn.py) and
    tests/conformance/concept_urn_cases.json pins this reader to it. Before,
    any tail after the prefix was returned as a "guid" -- cdr required a real
    GUID. None for anything else (a termbank URI, a non-GUID tail), which under
    a block keeps the point HIDDEN (the DPO-approved under-expose fallback,
    #472 Q3)."""
    if not isinstance(code_canonical, str):
        return None
    m = _CONCEPT_URN_RE.match(code_canonical) or _CONCEPT_LEGACY_RE.match(code_canonical)
    return m.group(1).lower() if m else None


def _point_lift(concept_guid, observed_iso, lifts: list[Block]):
    """Return the lift Block that exposes this (concept, date), else None.
    concept_guid is already parsed and observed_iso is the point's ISO date
    string (CDR points already carry ISO ``at``; lift dates are ISO too)."""
    if not concept_guid or not lifts:
        return None
    for lift in lifts:
        allowed = {str(g) for g in (lift.lift_concept_guids or [])}
        if concept_guid not in allowed:
            continue
        if lift.lift_from_date and observed_iso and observed_iso < lift.lift_from_date:
            continue
        if lift.lift_until_date and observed_iso and observed_iso > lift.lift_until_date:
            continue
        return lift
    return None


def filter_blocked_points(points, blocks: Iterable[Block]):
    """Spärr filter for CDR1 dict points, with indispensable-care lift exposure.

    Returns ``(kept_points, exposures)`` where ``exposures`` is a list of
    ``(point, lift)`` tuples for the Q4 special audit (#472). A point from a
    blocked clinic is EXPOSED only if an active ``indispensable_care`` lift on
    that clinic covers its concept (parsed from ``code``/``code_canonical``)
    AND its date. Everything else from a blocked clinic stays hidden; a point
    with a non-parseable code stays hidden (safe fallback)."""
    blocks = list(blocks)
    blocked = blocked_clinic_ids(blocks)
    if not blocked:
        return list(points), []
    lifts_by_scope: dict[str, list[Block]] = {}
    for b in blocks:
        if (b.source_scope_type == "clinic"
                and b.lift_kind == "indispensable_care"
                and b.lift_concept_guids):
            lifts_by_scope.setdefault(b.source_scope_id, []).append(b)

    kept, exposures = [], []
    for p in points:
        org = p.get("org_guid")
        if org not in blocked:
            kept.append(p)
            continue
        cg = concept_guid_from_canonical(p.get("code") or p.get("code_canonical"))
        lift = _point_lift(cg, p.get("at"), lifts_by_scope.get(str(org), []))
        if lift is not None:
            kept.append(p)
            exposures.append((p, lift))
    return kept, exposures


def has_any_active_block(blocks: Iterable[Block]) -> bool:
    """True iff the patient has at least one active block.

    Drives the PDL § 4 ¶ 3 metadata-only banner: shown even when every
    blocked row was already filtered out by org-scoping (the patient
    must know that *something* exists, but not what).
    """
    return any(b.is_active for b in blocks)
