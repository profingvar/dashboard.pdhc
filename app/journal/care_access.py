"""eps care-access-check — spärr and nödöppning (#406) on top of the patient
gate (app/journal/access.py, D9). Moved from record.pdhc unchanged (#1064).

    POST {EPS_BASE_URL}/api/v1/patients/<guid>/care-access-check
    Authorization: Bearer <the professional's own SSO bearer>
    {reader_care_unit_guid, reader_care_organisation_guid,
     author_clinic_guid, author_caregiver_guid}
    -> 200 {allowed, zone, access_basis, reason, emergency_access_guid}

eps owns the zone rule (care_access_policy.py: "no two consumers may enforce
different zone rules"), so the journal ASKS it rather than re-implementing it, with
the professional's bearer exactly as app/access.py asks for /clinics, and eps
audits every check (denials too).

The reader is the professional's affiliation unit that opened the patient.
The author is the unit where the journal post was written — the unit on the
post's `skapad` event in journal_provenance — so a post written at another
unit under an inre/yttre spärr is hidden from this reader unless there is a
live nödöppning for the reader's unit.

FAIL CLOSED. Anything but a well-formed 200 is `Undetermined`, and the caller
neither shows nor writes: a spärr that cannot be checked is treated as a
spärr, never as its absence. eps 404 is PatientNotFound.

`interpret()` is pure (status + body in, answer out) so the policy the journal
applies to eps's answer is tested without HTTP.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import requests
from flask import current_app

from app.journal.access import bearer, eps_base

TIMEOUT = 8.0

REASON_SV = {
    "inre_sparr": ("Uppgifterna är spärrade för andra vårdenheter (inre spärr). "
                   "Nödöppning görs i eps."),
    "yttre_sparr": ("Uppgifterna är spärrade för andra vårdgivare (yttre spärr). "
                    "Nödöppning görs i eps."),
    "no_sharing_consent": ("Patienten har inte samtyckt till sammanhållen journalföring "
                           "med din vårdgivare."),
}
MSG_UNDETERMINED = ("Spärrkontrollen i patientregistret (eps) kunde inte göras. Journalen "
                    "visas och ändras inte utan den (fail closed). Försök igen om en stund.")


class Undetermined(Exception):
    pass


class PatientNotFound(Exception):
    pass


@dataclass(frozen=True)
class CareAccess:
    allowed: bool
    basis: Optional[str] = None           # same_unit | same_org | cross_org_consent | emergency
    reason: Optional[str] = None          # eps refusal code when not allowed
    emergency_access_guid: Optional[str] = None

    @property
    def emergency(self) -> bool:
        return self.allowed and self.basis == "emergency"

    @property
    def message(self) -> str:
        return REASON_SV.get(self.reason or "", f"Åtkomst nekad av eps ({self.reason}).")


def interpret(status: int, body) -> CareAccess:
    if status == 404:
        raise PatientNotFound()
    if status != 200 or not isinstance(body, dict):
        raise Undetermined(f"eps {status}")
    allowed = body.get("allowed")
    if not isinstance(allowed, bool):
        raise Undetermined("eps answer without a boolean 'allowed'")
    if allowed:
        basis = body.get("access_basis")
        if not isinstance(basis, str) or not basis:
            # An allow with no basis cannot be logged honestly; do not act on it.
            raise Undetermined("eps allowed without access_basis")
        eg = body.get("emergency_access_guid")
        return CareAccess(True, basis=basis, emergency_access_guid=str(eg) if eg else None)
    return CareAccess(False, reason=str(body.get("reason") or "denied"))


def check(patient_guid: str, *, reader_unit: str, reader_org: Optional[str],
          author_unit: str, author_org: Optional[str]) -> CareAccess:
    base = eps_base()
    token = bearer()
    if not base or not token or not reader_unit or not author_unit:
        raise Undetermined("eps not configured" if not base else "missing input")
    try:
        r = requests.post(
            f"{base}/api/v1/patients/{patient_guid}/care-access-check",
            json={"reader_care_unit_guid": reader_unit,
                  "reader_care_organisation_guid": reader_org or "",
                  "author_clinic_guid": author_unit,
                  "author_caregiver_guid": author_org or ""},
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
            timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        raise Undetermined("eps unreachable")
    try:
        body = r.json()
    except ValueError:
        body = None
    return interpret(r.status_code, body)
