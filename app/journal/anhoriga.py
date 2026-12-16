"""#1104 — the care view of next-of-kin (anhörig) read access.

Reads eps with the professional's OWN SSO bearer (eps applies the same unit gate
as /patientkort):
  GET  /api/v1/patients/<guid>/proxy-grants      who may read this patient
  GET  /api/v1/patients/<guid>/proxy-access-log   who logged in / what was read
  POST /api/v1/patients/<guid>/proxy-grants/<g>/revoke   care withdraws a grant

Fail-soft: a missing config or an eps blip returns an empty view with a reason,
so the patient page still renders (the plans pattern). A 404 (out of scope, or
no grants) reads as "none", never an error — the professional is already on a
patient page they may see.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import requests

from app.journal.access import bearer, eps_base

TIMEOUT = 8.0


@dataclass
class AnhorigaView:
    grants: list = field(default_factory=list)
    log: list = field(default_factory=list)
    error: str | None = None


def _get(path: str):
    base = eps_base()
    token = bearer()
    if not base or not token:
        return None, "eps not configured"
    try:
        r = requests.get(f"{base}{path}",
                         headers={"Accept": "application/json",
                                  "Authorization": f"Bearer {token}"},
                         timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return None, "eps unreachable"
    if r.status_code == 404:
        return {}, None          # out of scope / none -> empty, not an error
    if r.status_code != 200:
        return None, f"eps {r.status_code}"
    try:
        return r.json(), None
    except ValueError:
        return None, "eps bad json"


def load(patient_guid: str) -> AnhorigaView:
    grants, gerr = _get(f"/api/v1/patients/{patient_guid}/proxy-grants")
    log, _ = _get(f"/api/v1/patients/{patient_guid}/proxy-access-log")
    return AnhorigaView(
        grants=(grants or {}).get("grants", []),
        log=(log or {}).get("events", []),
        error=gerr)


def revoke(patient_guid: str, grant_guid: str, reason: str | None = None):
    """Returns (ok, error). eps re-checks the unit gate; a 404 here means the
    grant is not this patient's or the reader is out of scope."""
    base = eps_base()
    token = bearer()
    if not base or not token:
        return False, "eps not configured"
    try:
        r = requests.post(
            f"{base}/api/v1/patients/{patient_guid}/proxy-grants/{grant_guid}/revoke",
            json={"reason": reason or ""},
            headers={"Accept": "application/json",
                     "Authorization": f"Bearer {token}"},
            timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        return False, "eps unreachable"
    if r.status_code == 200:
        return True, None
    return False, f"eps {r.status_code}"
