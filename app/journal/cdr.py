"""cdr1 client for the journal (#1055, D1; moved from record.pdhc, #1064).

TWO KEYS, so a leaked read key can never write (plan step 3):

  WRITES  cdr's journal door (cdr.pdhc/cdr_app/app/api/record_write.py,
          #1054; dashboard is its second writer since #1064 step 1) —
          Encounter, ClinicalImpression and (T-0014) the
          Clinical Note, an Observation, with
          X-Source-Service: dashboard.pdhc + DASHBOARD_JOURNAL_WRITE_KEY:

    POST {CDR1_BASE_URL}/api/v1/record/fhir/<Type>          -> 201, version 1
    PUT  {CDR1_BASE_URL}/api/v1/record/fhir/<Type>/<guid>   -> 200, version n+1
         If-Match: W/"<n>"  (428 without, 412 when stale)

          cdr versions a post written by record.pdhc OR dashboard.pdhc
          (JOURNAL_SOURCES), so the posts record wrote before the move can
          still be corrected and voided here.

  READS   /api/v1/fhir/* with dashboard's existing read key
          DASHBOARD_PDHC_SERVICE_KEY (read-only in cdr's KNOWN_FHIR_SERVICES):

    GET /api/v1/fhir/<Type>/<guid>/_history   every version
    GET /api/v1/fhir/events, /Observation/<id>/_history/<n>  (vidimering feed)

Headers on every call: X-Source-Service: dashboard.pdhc, X-Service-Key, and
X-Operator-User-Guid (cdr logs reads and writes on that person's behalf,
read_audit.ON_BEHALF_SERVICES names dashboard.pdhc). Writes add
X-Patient-Org-Guid (Rule 24), X-Operator-User-Role and X-Org-Guid.

A read under nödöppning sends X-Access-Basis: break_glass with the eps grant,
and an answer without X-CDR-Read-Audit-Id is refused here.

UNSET URL or key means the journal refuses BY NAME (`NotConfigured`); there
is no fallback key and no fallback URL (#833).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote

import requests
from flask import current_app

SOURCE = "dashboard.pdhc"
#: reads: dashboard's existing read-only key on cdr1
READ_KEY_CONFIG = "DASHBOARD_PDHC_SERVICE_KEY"
#: writes through /api/v1/record: dashboard's OWN write key (#1064 step 2, rc15)
WRITE_KEY_CONFIG = "DASHBOARD_JOURNAL_WRITE_KEY"
BASE_CONFIG = "CDR1_BASE_URL"
TYPES = ("Encounter", "ClinicalImpression")
#: T-0014: plus the spontaneous Clinical Note, which is an Observation.
WRITE_TYPES = TYPES + ("Observation",)
TIMEOUT = 15.0


class CdrError(Exception):
    status = 503
    message = "Journaldatabasen cdr1 svarade inte. Försök igen om en stund."


class NotConfigured(CdrError):
    def __init__(self, name: str):
        super().__init__(name)
        self.message = (f"Journalen är inte konfigurerad: {name} är inte satt i dashboard.pdhc. "
                        "Journalposter kan varken läsas eller skrivas förrän driften satt den.")


class Unavailable(CdrError):
    pass


class Redirected(CdrError):
    """cdr answered 3xx: it sent the call to its login page, i.e. it did not
    take dashboard's key on this path. Never a transient error (#1061: a person
    bearer on /api/v1/fhir/ got exactly this, 302, and read as "try again")."""
    def __init__(self, status: int):
        super().__init__(f"cdr {status}")
        self.status = status
        self.message = (f"Journaldatabasen cdr1 skickade anropet till sin inloggning ({status}) "
                        "i stället för att svara: dashboard.pdhc:s läsnyckel godtogs inte. "
                        "Kontakta driften; att försöka igen hjälper inte.")


class Refused(CdrError):
    """cdr answered with a refusal; `status` is cdr's."""
    def __init__(self, status: int, text: str):
        super().__init__(f"cdr {status}: {text}")
        self.status = status
        self.text = text
        if status == 412:
            self.message = ("Posten har ändrats sedan du öppnade den (någon annan hann före). "
                            "Ladda om sidan och försök igen.")
        else:
            self.message = f"Journaldatabasen cdr1 nekade ändringen ({status}): {text}"


@dataclass(frozen=True)
class Written:
    id: str
    version: int
    resource: dict


def _config(write: bool = False) -> tuple[str, str]:
    """(base, key). `write` picks the write key; the default is the read key.
    Called with no argument by the services to refuse by name early."""
    name = WRITE_KEY_CONFIG if write else READ_KEY_CONFIG
    base = (current_app.config.get(BASE_CONFIG) or "").strip().rstrip("/")
    key = (current_app.config.get(name) or "").strip()
    if not base:
        raise NotConfigured(BASE_CONFIG)
    if not key:
        raise NotConfigured(name)
    return base, key


def check_configured() -> None:
    """Both keys and the URL, before a write starts (refuse by name)."""
    _config()
    _config(write=True)


def _headers(key: str, operator: str, session_id: Optional[str]) -> dict:
    h = {"Accept": "application/fhir+json, application/json",
         "X-Source-Service": SOURCE, "X-Service-Key": key,
         "X-Operator-User-Guid": operator}
    if session_id:
        h["X-Operator-Session-Id"] = session_id
    return h


def _version_of(resource: dict) -> int:
    try:
        return int(((resource or {}).get("meta") or {}).get("versionId"))
    except (TypeError, ValueError):
        raise Unavailable("cdr answer without meta.versionId")


def _issue_text(r) -> str:
    try:
        body = r.json()
        return str(((body.get("issue") or [{}])[0].get("details") or {}).get("text") or "")[:300]
    except Exception:  # noqa: BLE001
        return ""


def history(resource_type: str, guid: str, *, operator: str, session_id: Optional[str] = None,
            break_glass_reason: Optional[str] = None) -> list[dict]:
    """Every version of one post, OLDEST FIRST. [] when cdr has none (404)."""
    if resource_type not in TYPES:
        raise ValueError(f"not a journal type: {resource_type}")
    base, key = _config()
    h = _headers(key, operator, session_id)
    if break_glass_reason:
        h["X-Access-Basis"] = "break_glass"
        h["X-Break-Glass-Reason"] = quote(break_glass_reason[:500], safe="")
    try:
        r = requests.get(f"{base}/api/v1/fhir/{resource_type}/{guid}/_history",
                         headers=h, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        raise Unavailable("cdr unreachable")
    if r.status_code == 404:
        return []
    if r.status_code != 200:
        raise Unavailable(f"cdr {r.status_code}")
    if break_glass_reason and not (r.headers or {}).get("X-CDR-Read-Audit-Id"):
        # cdr must confirm it logged a break-glass read; unconfirmed = not served.
        raise Unavailable("break-glass read without X-CDR-Read-Audit-Id")
    try:
        bundle = r.json()
    except ValueError:
        raise Unavailable("cdr body")
    out = []
    for e in (bundle or {}).get("entry") or []:
        res = (e or {}).get("resource")
        if isinstance(res, dict) and res.get("resourceType") == resource_type \
                and res.get("id") == guid:
            out.append(res)
    out.sort(key=_version_of)
    return out


def _write(method: str, resource_type: str, body: dict, *, guid: Optional[str],
           if_match: Optional[str], operator: str, role: str, patient_unit: str,
           session_id: Optional[str], author_unit: Optional[str] = None) -> Written:
    """`author_unit`: the performer's unit when it is not the patient's."""
    if resource_type not in WRITE_TYPES:
        raise ValueError(f"not a writable type: {resource_type}")
    base, key = _config(write=True)
    h = _headers(key, operator, session_id)
    h.update({"Content-Type": "application/fhir+json", "X-Patient-Org-Guid": patient_unit,
              "X-Org-Guid": author_unit or patient_unit, "X-Operator-User-Role": role,
              "X-Request-Id": str(uuid.uuid4())})
    url = f"{base}/api/v1/record/fhir/{resource_type}"
    if guid:
        url += f"/{guid}"
        h["If-Match"] = if_match or ""
    fn = requests.put if method == "PUT" else requests.post
    try:
        r = fn(url, json=body, headers=h, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        # The write may or may not have landed; the page's "version without an
        # event" flag shows it if it did.
        raise Unavailable("cdr unreachable")
    if r.status_code not in (200, 201):
        if 400 <= r.status_code < 500:
            raise Refused(r.status_code, _issue_text(r))
        raise Unavailable(f"cdr {r.status_code}")
    try:
        res = r.json()
    except ValueError:
        raise Unavailable("cdr body")
    if not isinstance(res, dict) or not res.get("id"):
        raise Unavailable("cdr answer without id")
    return Written(id=str(res["id"]), version=_version_of(res), resource=res)


def create(resource_type: str, body: dict, **kw) -> Written:
    return _write("POST", resource_type, body, guid=None, if_match=None, **kw)


def update(resource_type: str, guid: str, body: dict, *, current_version: int, **kw) -> Written:
    return _write("PUT", resource_type, body, guid=guid,
                  if_match=f'W/"{int(current_version)}"', **kw)
