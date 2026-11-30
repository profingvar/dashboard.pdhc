"""The functional-address roles, read from sso's role register (#1065, C3).

An address is (the unit a note is written at, a CARE role). Which care roles
exist is sso's business, not dashboard's: sso.pdhc keeps the register
(`app/src/models/role.py`, SU-edit-only, zone `care` vs `analysis`) and
serves it at

    GET {SSO_BASE_URL}/api/registry/roles
        -> [{"guid", "code", "display_name", "zone", "permitted_phases"}, ...]

whose read is open to any authenticated sso user (`@require_auth`). So the
credential is THE PERSON'S OWN SSO BEARER, the one dashboard already forwards
to eps and request — no service key, no new key. (sso's /me/service-style
client pair is not needed: the existing endpoint does not take it, and
sending a secret where it is not checked would only spread it.)

Only zone `care` roles are addresses. A new care role an SU adds in sso
(C3: undersköterska, fysioterapeut, ...) becomes an address with no change
here — and gets INBOX NOTIFICATIONS ONLY: the journal itself still opens for
läkare and sjuksköterska alone (D9, app/journal/access.CARE_ROLES).

LABEL: sso's register has one `display_name` per role, in English for the
seed roles ("Other care professional"). The three seed roles keep their
Swedish names here (läkare, sjuksköterska, övrig vårdpersonal); a role an SU
adds is shown by the display_name the SU gave it.

CACHE: the register is reference data, the same for everyone, so it is kept
per app (per gunicorn worker) for TTL seconds after a good read.

FAILS SAFE: if sso does not answer, answers badly, lists no care role, or
there is no bearer to ask with, the three known roles are used BY NAME and
the reason is logged (warning) — never an empty list, which would silently
hide every inbox. A failure is cached for FAIL_TTL seconds so a down sso is
not asked on every page.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass

import requests
from flask import current_app

from app.journal.models import ADDRESS_ROLES, ADDRESS_SV

TTL = 300.0
FAIL_TTL = 30.0
TIMEOUT = 5.0
PATH = "/api/registry/roles"
#: what a role code may be to become an address (journal_recipient.role is
#: varchar(64) and ck_jrcpt_role, since jrnl1065b, accepts this shape)
CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: the three care roles sso seeds, by name — the fail-safe list
FALLBACK = tuple((r, ADDRESS_SV[r]) for r in ADDRESS_ROLES)
KNOWN_SV = dict(FALLBACK)

_lock = threading.Lock()


@dataclass(frozen=True)
class Register:
    roles: tuple            # ((code, label), ...) in sso's order
    source: str             # "sso" | "fallback"
    error: str = ""         # why the fallback is in use

    @property
    def codes(self) -> tuple:
        return tuple(c for c, _ in self.roles)


class _Unusable(Exception):
    pass


def _fetch() -> tuple:
    from app.journal.access import bearer
    base = str(current_app.config.get("SSO_BASE_URL") or "").strip().rstrip("/")
    if not base:
        raise _Unusable("SSO_BASE_URL is not set")
    token = bearer()
    if not token:
        raise _Unusable("no sso bearer in this request")
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    try:
        from app.services.session_headers import outbound_session_headers
        headers.update(outbound_session_headers())
    except Exception:  # noqa: BLE001 - best effort, as in every other client
        pass
    try:
        r = requests.get(base + PATH, headers=headers, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException as e:
        raise _Unusable(f"sso did not answer ({type(e).__name__})")
    if r.status_code != 200:
        raise _Unusable(f"sso answered {r.status_code}")
    try:
        rows = r.json()
    except ValueError:
        raise _Unusable("sso's answer was not JSON")
    if not isinstance(rows, list):
        raise _Unusable("sso's answer was not a list")
    out, skipped = [], []
    for row in rows:
        if not isinstance(row, dict) or row.get("zone") != "care":
            continue
        code = str(row.get("code") or "").strip().lower()
        if not CODE_RE.match(code) or code in (c for c, _ in out):
            skipped.append(code or "?")
            continue
        label = KNOWN_SV.get(code) or str(row.get("display_name") or "").strip() or code
        out.append((code, label[:128]))
    if skipped:
        current_app.logger.warning("address roles: sso care role(s) %s skipped (code shape)",
                                   skipped)
    if not out:
        raise _Unusable("sso listed no care role")
    return tuple(out)


def register() -> Register:
    """The care roles that are functional addresses now. Never empty."""
    cache = current_app.extensions.setdefault("address_roles_cache", {})
    now = time.monotonic()
    with _lock:
        reg, until = cache.get("reg"), cache.get("until", 0.0)
        if reg is not None and now < until:
            return reg
    try:
        reg, ttl = Register(roles=_fetch(), source="sso"), TTL
    except _Unusable as e:
        current_app.logger.warning(
            "address roles: sso's role register could not be read (%s); using the three "
            "known care roles (doctor, nurse, other_care) instead", e)
        reg, ttl = Register(roles=FALLBACK, source="fallback", error=str(e)), FAIL_TTL
    with _lock:
        cache["reg"], cache["until"] = reg, now + ttl
    return reg


def codes() -> tuple:
    return register().codes


def label(code: str) -> str:
    """Swedish label of a role, also for one no longer in the register (an
    old address keeps its name)."""
    for c, sv in register().roles:
        if c == code:
            return sv
    return KNOWN_SV.get(code, code)
