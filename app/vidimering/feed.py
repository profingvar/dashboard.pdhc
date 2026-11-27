"""cdr1's change feed and Observation versions, as the vidimering sync reads
them (moved from record.pdhc, #1064).

    GET {CDR1_BASE_URL}/api/v1/fhir/events?since=<seq>&resource_type=Observation&_count=<n>
    GET {CDR1_BASE_URL}/api/v1/fhir/Observation/<id>/_history/<n>

The journal's READ key (DASHBOARD_PDHC_SERVICE_KEY): dashboard's entry in
cdr's KNOWN_FHIR_SERVICES is READ-ONLY; its blob is organisation-blind, so the
feed is the whole repository's. No X-Operator-User-Guid: the sync is the
machine's work whoever triggered it, and cdr logs the reads as
dashboard.pdhc's own.

Since #1056 (cdr.pdhc) each Observation event carries `status`,
`patient_org_guid` (the PATIENT's unit at order time — observation.
patient_org_guid, not org_guid which is the performer, #768),
`requester_user_guid` (the orderer, from request.pdhc via gateway),
`service_request_guid`, `data_origin` and `source`; null when absent.
"""
from __future__ import annotations

from typing import Optional

import requests

from app.journal import cdr

TIMEOUT = 15.0


class FeedError(Exception):
    pass


def _get(path: str, params: Optional[dict] = None):
    base, key = cdr._config()           # NotConfigured by name when unset
    try:
        r = requests.get(f"{base}{path}", params=params,
                         headers={"Accept": "application/fhir+json, application/json",
                                  "X-Source-Service": cdr.SOURCE, "X-Service-Key": key},
                         timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        raise FeedError("cdr1 unreachable")
    return r


def events(since: int, count: int) -> list[dict]:
    r = _get("/api/v1/fhir/events", {"since": int(since), "resource_type": "Observation",
                                     "_count": int(count)})
    if r.status_code != 200:
        raise FeedError(f"cdr1 events {r.status_code}")
    try:
        body = r.json()
    except ValueError:
        raise FeedError("cdr1 events body")
    evs = (body or {}).get("events")
    if not isinstance(evs, list):
        raise FeedError("cdr1 events shape")
    out = [e for e in evs if isinstance(e, dict) and isinstance(e.get("seq"), int)]
    out.sort(key=lambda e: e["seq"])
    return out


def vread(observation_id: str, version: int) -> Optional[dict]:
    """The version, or None when cdr1 answers 404 (not there)."""
    r = _get(f"/api/v1/fhir/Observation/{observation_id}/_history/{int(version)}")
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise FeedError(f"cdr1 vread {r.status_code}")
    try:
        res = r.json()
    except ValueError:
        raise FeedError("cdr1 vread body")
    if not isinstance(res, dict) or res.get("resourceType") != "Observation" \
            or str(res.get("id")) != str(observation_id):
        raise FeedError("cdr1 vread shape")
    return res
