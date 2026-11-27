"""May this caller open THIS patient's journal? (D9, Rule 24) — ported
from record.pdhc/app/access.py with the journal (#1064).

LAYERED ON dashboard's own gate, never replacing it (plan R7):

  1. the front door (app/auth._dashboard_access_allowed): a journal path is
     CARE-DELIVERY ONLY (`_is_journal_path`), so the secondary-use basis that
     opens the patient dashboard never reaches the journal;
  2. THIS gate, D9 exactly as in record: an SU, OR a professional whose
     affiliation to one of the care units the patient is ACTIVELY listed at
     carries the role läkare (`doctor`) or sjuksköterska (`nurse`). The role is
     read from THAT affiliation — a doctor at unit A who is `other_care` at
     unit B may not open B's patients. Dashboard's own patient gate accepts a
     care role anywhere, which is weaker, so it is not used here;
  3. spärr per post: eps care-access-check (app/journal/care_access.py).

The journal's roles are record's narrow set ("doctor", "nurse") plus SU — not
dashboard's wider CARE_ROLES. The DB CHECK ck_jprov_role demands it anyway.

WHERE THE PATIENT'S UNITS COME FROM: eps, asked with the caller's OWN bearer:
    GET {EPS}/api/v1/patients/<guid>/clinics -> [{care_unit_guid, name}]

THREE OUTCOMES THAT MUST NOT COLLAPSE: allowed; refused by a named code;
undetermined (eps could not be asked) -> 503, never a denial.

THE LOG: every patient route writes `dashboard_audit` rows (append-only, B6):
  journal_read      a read that was served
  journal_attempt   BEFORE a write runs; a write that cannot be logged is
                    not made
  journal_write     the outcome of a write that succeeded
  journal_refused   any refusal (the gate's, or the action's)
with the action, outcome, basis and counts in `payload_snapshot` — never a
personnummer, never journal text.

DORMANT until a `journal_cutover` row exists (#1064 step 5): every journal
page and API answers 503 by name.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
from typing import Callable, Optional

import requests
from flask import current_app, g, jsonify, render_template, request, session

EPS_TIMEOUT = 8.0

#: läkare and sjuksköterska — record's narrow set (D9). NOT app.dashboard.
#: access.CARE_ROLES, which also admits other care roles.
CARE_ROLES = frozenset({"doctor", "nurse"})

MSG_DORMANT = ("Journalen flyttas hit från record.pdhc – den är inte i drift ännu. "
               "Inga journalposter kan läsas eller skrivas här förrän flytten är klar.")


# ---------------------------------------------------------------- the blob

def affiliations(blob: Optional[dict]) -> list[dict]:
    """Active affiliations (sso lists only active ones), unit guids lower-case."""
    out = []
    for a in (blob or {}).get("affiliations") or []:
        if not isinstance(a, dict):
            continue
        unit = str(a.get("care_unit_guid") or "").strip().lower()
        if unit:
            out.append({"care_unit_guid": unit,
                        "care_unit_name": a.get("care_unit_name") or unit,
                        "care_organisation_guid": str(a.get("care_organisation_guid")
                                                      or "").strip().lower() or None,
                        "role": str(a.get("role") or "").strip().lower()})
    return out


def scope_unit_guids(blob: Optional[dict]) -> list[str]:
    """Rule 24: affiliations[].care_unit_guid and ONLY that."""
    return [a["care_unit_guid"] for a in affiliations(blob)]


def is_su(blob: Optional[dict]) -> bool:
    return bool((blob or {}).get("is_su_admin"))


def user_label(blob: Optional[dict]) -> str:
    b = blob or {}
    return str(b.get("display_name") or b.get("email") or b.get("user_guid") or "")


def bearer() -> Optional[str]:
    """The caller's own SSO bearer, forwarded to eps/icd11/request (never
    logged): record's on-behalf bearer (g.forwarded_bearer) first, else the
    session's. In AUTH_MODE=off there is none unless DEV_BEARER is set."""
    fwd = getattr(g, "forwarded_bearer", None)
    if fwd:
        return fwd
    if current_app.config.get("AUTH_MODE", "off") == "off":
        return current_app.config.get("DEV_BEARER") or None
    try:
        return session.get("sso_token")
    except RuntimeError:
        return None


def eps_base() -> str:
    """dashboard keeps eps's URL under the config key IPS_BASE_URL (#1019)."""
    return (current_app.config.get("IPS_BASE_URL") or "").strip().rstrip("/")


# ---------------------------------------------------------------- dormant

def journal_active() -> bool:
    from app.journal.models import JournalCutover
    try:
        return JournalCutover.query.first() is not None
    except Exception:  # noqa: BLE001 - table missing = not migrated = dormant
        from app.models import db
        db.session.rollback()
        return False


def dormant_response():
    if request.path.startswith("/api/"):
        return jsonify({"error": "journal_dormant", "message": MSG_DORMANT}), 503
    return render_template("journal/message.html", title="Journalen",
                           text=MSG_DORMANT), 503


# ---------------------------------------------------------------- the policy

@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: str            # su_admin | same_unit | <refusal code>
    status: int = 200
    role: str = ""       # su_admin | doctor | nurse
    unit_guid: str = ""  # the affiliation unit that opened the patient
    message: str = ""


class Undetermined(Exception):
    pass


class PatientNotFound(Exception):
    pass


REFUSALS = {
    "no_care_unit": "Ditt konto har ingen aktiv affiliering till någon vårdenhet.",
    "wrong_role": ("Du är knuten till patientens vårdenhet, men inte som läkare eller "
                   "sjuksköterska. Journalen kräver någon av de rollerna (D9)."),
    "other_unit": "Patienten är inte listad vid någon av de vårdenheter du är knuten till.",
    "patient_not_found": "Patienten finns inte, eller ligger utanför din behörighet.",
    "undetermined": ("Patientens vårdenhet kunde inte fastställas (patientregistret eps "
                     "svarade inte). Åtkomsten nekades i stället för att ges okontrollerad."),
}


def decide(blob: Optional[dict], patient_units: Optional[list[str]]) -> Decision:
    """The policy. `patient_units` None = not asked (only valid for an SU)."""
    if is_su(blob):
        return Decision(True, "su_admin", role="su_admin")
    if not blob or blob.get("user_type") != "professional":
        return Decision(False, "no_care_unit", 403, message=REFUSALS["no_care_unit"])
    affs = affiliations(blob)
    if not affs:
        return Decision(False, "no_care_unit", 403, message=REFUSALS["no_care_unit"])
    units = {str(u).strip().lower() for u in (patient_units or [])}
    at_patient_units = [a for a in affs if a["care_unit_guid"] in units]
    if not at_patient_units:
        return Decision(False, "other_unit", 403, message=REFUSALS["other_unit"])
    for a in at_patient_units:
        if a["role"] in CARE_ROLES:
            return Decision(True, "same_unit", role=a["role"], unit_guid=a["care_unit_guid"])
    return Decision(False, "wrong_role", 403, message=REFUSALS["wrong_role"])


def eps_patient_units(patient_guid: str) -> list[str]:
    """Unit guids the patient is actively listed at, per eps, asked with the
    caller's bearer. Raises PatientNotFound (eps 404) or Undetermined."""
    base = eps_base()
    token = bearer()
    if not base or not token:
        raise Undetermined("eps not configured" if not base else "no bearer")
    try:
        r = requests.get(f"{base}/api/v1/patients/{patient_guid}/clinics",
                         headers={"Accept": "application/json",
                                  "Authorization": f"Bearer {token}"},
                         timeout=EPS_TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        raise Undetermined("eps unreachable")
    if r.status_code == 404:
        raise PatientNotFound()
    if r.status_code != 200:
        raise Undetermined(f"eps {r.status_code}")
    try:
        data = r.json()
    except ValueError:
        raise Undetermined("eps body")
    if not isinstance(data, list):
        raise Undetermined("eps shape")
    platform = {k.lower(): v for k, v in dict(r.headers or {}).items()}.get("x-pdhc-patient-guid")
    if platform and str(platform).strip().lower() != patient_guid:
        raise PatientNotFound()
    out = []
    for c in data:
        if isinstance(c, dict):
            u = str(c.get("care_unit_guid") or c.get("organisation_guid") or "").strip().lower()
            if u and u not in out:
                out.append(u)
    return out


def check_patient(patient_guid: str,
                  units_lookup: Callable[[str], list[str]] = None) -> Decision:
    blob = getattr(g, "access_blob", None)
    if is_su(blob):
        return decide(blob, None)
    lookup = units_lookup or eps_patient_units
    if not scope_unit_guids(blob):
        return decide(blob, [])
    try:
        units = lookup(patient_guid)
    except PatientNotFound:
        return Decision(False, "patient_not_found", 404, message=REFUSALS["patient_not_found"])
    except Undetermined:
        return Decision(False, "undetermined", 503, message=REFUSALS["undetermined"])
    return decide(blob, units)


def _norm_guid(raw: str) -> Optional[str]:
    import uuid as _u
    try:
        return str(_u.UUID(str(raw)))
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------- the route gate

def patient_route(action: str, write: bool = False):
    """Dormant check + D9 gate + dashboard_audit for every journal route that
    touches one patient. See the module docstring for the event types.

    `write=True`: a `journal_attempt` row is written BEFORE the route runs,
    and if it cannot be stored nothing is done. The outcome row after the
    route cannot undo a write that already happened (the change has its own
    journal_provenance row and cdr's audit), so a failure there is logged
    loudly instead of turning a done write into a 503. A READ that cannot be
    logged is not served."""
    from app.journal import audit

    def deco(fn):
        @wraps(fn)
        def inner(*args, **kwargs):
            if not journal_active():
                return dormant_response()
            raw = kwargs.get("patient_guid")
            guid = _norm_guid(raw)
            if guid is None:
                return _refusal(Decision(False, "patient_not_found", 404,
                                         message=REFUSALS["patient_not_found"]))
            kwargs["patient_guid"] = guid
            g.audit_detail = {}
            decision = check_patient(guid)
            if not decision.allowed:
                audit.write(guid, action, "denied", decision.status, None,
                            {"refused": decision.code}, write=write)
                return _refusal(decision)
            g.access_decision = decision
            if write and not audit.write(guid, action, "attempt", 0, decision.code, {},
                                         write=True):
                return _refusal(Decision(False, "audit_failed", 503, message=(
                    "Åtgärden kunde inte loggas och utfördes därför inte. Försök igen.")))
            resp = fn(*args, **kwargs)
            status = getattr(resp, "status_code", None)
            if status is None and isinstance(resp, tuple) and len(resp) > 1:
                status = resp[1]
            status = int(status or 200)
            ok = audit.write(guid, action, "served" if status < 400 else "denied", status,
                             decision.code, dict(getattr(g, "audit_detail", None) or {}),
                             write=write)
            if not ok and write:
                current_app.logger.error("outcome audit row missing after write %s", action)
            elif not ok and status < 400:
                return _refusal(Decision(False, "audit_failed", 503, message=(
                    "Läsningen kunde inte loggas och visas därför inte. Försök igen.")))
            return resp
        return inner
    return deco


def _refusal(decision: Decision):
    if request.path.startswith("/api/"):
        return jsonify({"error": decision.code, "message": decision.message}), decision.status
    return render_template("journal/refused.html", decision=decision), decision.status
