"""#1068 — the "Beställ vård" link: open request.pdhc's create page for this patient.

Operator decision 2026-12-02: the button carries ONLY the patient — no
decision, no reason — plus the patient's care unit when dashboard already
knows it (the journal's access Decision.unit_guid: the affiliation unit that
opened the patient). Never a personnummer.

    <REQUEST_BASE_URL>/service-requests/create?patient=<guid>[&org=<unit guid>]

request.pdhc trusts none of it: it preselects the patient only when the
patient is in the list it builds itself for the unit and the user, and it
re-checks the patient on POST. This module only builds a link for the browser.

The base is the same REQUEST_BASE_URL dashboard already uses to call
request.pdhc (request_client.resolve_base_url: config, then environment). Its
value is the public subdomain (#830), so it is also the right address for the
browser. Unset -> None and the caller shows no button: no fabricated default
(#833).

The button itself goes into #1066's second (patient) row; it is wired there.
"""
from __future__ import annotations

import uuid
from typing import Optional
from urllib.parse import urlencode

from app.services.request_client import resolve_base_url

CREATE_PATH = "/service-requests/create"


def _guid(value) -> Optional[str]:
    """A canonical lower-case guid, or None. Anything else is dropped."""
    if value is None:
        return None
    raw = str(value).strip()
    if len(raw) != 36:
        return None
    try:
        return str(uuid.UUID(raw))
    except (ValueError, TypeError):
        return None


def order_care_url(patient_guid, unit_guid=None) -> Optional[str]:
    """The "Beställ vård" URL, or None when there is nothing safe to link to.

    None when REQUEST_BASE_URL is unset or not http(s), or when the patient
    guid is not a guid. A unit that is not a guid is left out (request then
    picks the unit itself), never passed through.
    """
    base = (resolve_base_url() or "").strip().rstrip("/")
    if not base.startswith(("https://", "http://")):
        return None
    patient = _guid(patient_guid)
    if not patient:
        return None
    params = [("patient", patient)]
    unit = _guid(unit_guid)
    if unit:
        params.append(("org", unit))
    return f"{base}{CREATE_PATH}?{urlencode(params)}"
