"""Medical decisions (#1057, plan §7 stage 5). Moved from record.pdhc (#1064):
the profile URLs keep the record.pdhc.se name on purpose (B3, names not addresses).

A decision is a ClinicalImpression in cdr1 (D1), written through cdr's record
door exactly like stage 3's journal note, and told apart from a note by
`post_kind = 'beslut'` on record's own events (rec0004) and by the
JournalBeslut profile in the resource.

WHO MAY DECIDE — operator decision 2026-11-25, RATIFIED: a LÄKARE at the
patient's care unit, or an SU. Never a sjuksköterska. That covers creating,
signing, correcting and voiding a decision and the follow-up order made from
it; countersigning stays läkare only (D5). The database holds the role rule
too (ck_jprov_beslut_role).

WHAT A DECISION HOLDS (IG profile JournalBeslut, plan §7 stage 5):

  summary         the assessment and decision in free text (required)
  description     a short heading / question (optional)
  supportingInfo  underlag: VIDIMERADE results — version-specific
                  `Observation/<id>/_history/<n>` taken from record's own
                  completed vidimering tasks — and other journal posts of the
                  patient (`Encounter|ClinicalImpression/<id>/_history/<n>`)
  finding         per chosen result, an optional interpretation (basis)
  problem         diagnoses, coded BY icd11.pdhc (it owns ICD-11 coding and
                  the register in cdr2, D2 from #1005). record sends each code
                  with the professional's own bearer, naming this decision and
                  its vårdkontakt; icd11 writes the Condition to cdr2 linked
                  back. The reference here is LOGICAL — identifier
                  https://cdr.pdhc.se/fhir/Condition|<guid>, assigner cdr2 —
                  because a literal `Condition/<id>` would resolve in cdr1,
                  where the Condition is not (the EPS link's form, #984/#985).
  extension       journal-patientinformation: information given to the
                  patient (required with the extension) and the patient's
                  inställning
  encounter       the vårdkontakt (D2: mandatory)

beslut-1 (the IG invariant) is enforced here: a decision without underlag,
finding or problem is refused.

ORDER OF WRITES: the decision's id is minted HERE first (cdr's door accepts a
body id it does not hold), so icd11 can name the decision on the Condition
before the decision exists; every code is validated with icd11 before the
first Condition is written; the decision is written last. If the decision
write fails after Conditions were written, the refusal NAMES them (there is no
cross-service transaction, and nothing is hidden).

FOLLOW-UP ORDER: "ny beställning" makes a DRAFT ServiceRequest in
request.pdhc with the professional's own bearer (request takes no service
key), `supportingInfo -> ClinicalImpression/<id>/_history/<n>`, the
decision's encounter and a reason. The clinician sends it from request.pdhc.
record keeps no copy: the decision page reads its orders back from request
(`GET /api/v1/patients/<g>/ServiceRequest?supporting-info=...`, #1057).
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import requests
from flask import current_app

from app.journal.access import bearer

KIND = "beslut"
PROFILE = "https://record.pdhc.se/fhir/StructureDefinition/journal-beslut"
PATINFO_EXT = "https://record.pdhc.se/fhir/StructureDefinition/journal-patientinformation"
CDR_CONDITION_SYSTEM = "https://cdr.pdhc.se/fhir/Condition"
#: where icd11 writes diagnoses (D2 from #1005)
CONDITION_CDR = "cdr2"
ICD11_CONFIG = "ICD11_BASE_URL"
REQUEST_CONFIG = "REQUEST_BASE_URL"
TIMEOUT = 15.0
MAX_CODES = 5
MAX_UNDERLAG = 40

MSG_WHO = ("Medicinska beslut fattas av läkare vid patientens vårdenhet eller av en "
           "administratör (SU) – inte av sjuksköterskor (operatörsbeslut 2026-11-25).")
MSG_BESLUT_1 = ("Ett beslut ska ha spårbart underlag: välj minst ett vidimerat svar eller "
                "en journalpost, eller ange en diagnos (beslut-1).")

_REF = re.compile(r"^(Observation|Encounter|ClinicalImpression)/"
                  r"([0-9a-fA-F-]{36})/_history/([1-9][0-9]{0,5})$")
_CODE = re.compile(r"^[A-Za-z0-9.&/:-]{2,64}$")


class DecisionError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


def may_decide(actor) -> bool:
    """Operator 2026-11-25: läkare at the patient's unit, or SU. Pure."""
    if getattr(actor, "su", False):
        return True
    return actor.role == "doctor" and bool(actor.unit_guid)


def parse_ref(ref: str) -> Optional[tuple[str, str, int]]:
    m = _REF.match((ref or "").strip())
    if not m:
        return None
    return m.group(1), m.group(2).lower(), int(m.group(3))


# ---------------------------------------------------------------- the form

@dataclass
class Form:
    summary: str
    description: str
    effective: Optional[str]
    underlag: list = field(default_factory=list)       # refs, version-specific
    findings: dict = field(default_factory=dict)       # Observation ref -> basis
    codes: list = field(default_factory=list)          # ICD-11 codes
    info: str = ""
    installning: str = ""


def _text(form, key: str, limit: int = 20000) -> str:
    t = (form.get(key) or "").replace("\r\n", "\n").strip()
    if len(t) > limit:
        raise DecisionError(400, "form", f"Texten i fältet är för lång (högst {limit} tecken).")
    return t


def parse_form(form, *, parse_local) -> Form:
    summary = _text(form, "summary")
    if not summary:
        raise DecisionError(400, "form", "Skriv bedömning och beslut.")
    refs = []
    for raw in form.getlist("underlag") if hasattr(form, "getlist") else form.get("underlag", []):
        p = parse_ref(raw)
        if p is None:
            raise DecisionError(400, "form", "Ett valt underlag är inte en versionsspecifik "
                                "referens.")
        ref = f"{p[0]}/{p[1]}/_history/{p[2]}"
        if ref not in refs:
            refs.append(ref)
    if len(refs) > MAX_UNDERLAG:
        raise DecisionError(400, "form", f"Högst {MAX_UNDERLAG} underlag per beslut.")
    findings = {}
    for ref in refs:
        if ref.startswith("Observation/"):
            basis = _text(form, f"fynd::{ref}", 2000)
            if basis:
                findings[ref] = basis
    codes = []
    for line in _text(form, "problem_codes", 1000).splitlines():
        c = line.strip()
        if not c:
            continue
        if not _CODE.match(c):
            raise DecisionError(400, "form", f"”{c[:40]}” ser inte ut som en ICD-11-kod.")
        if c not in codes:
            codes.append(c)
    if len(codes) > MAX_CODES:
        raise DecisionError(400, "form", f"Högst {MAX_CODES} diagnoser per beslut.")
    info = _text(form, "information")
    installning = _text(form, "installning")
    if installning and not info:
        raise DecisionError(400, "form", "Ange vilken information patienten fått när du anger "
                            "patientens inställning.")
    if not (refs or codes):
        raise DecisionError(400, "beslut_1", MSG_BESLUT_1)
    return Form(summary=summary, description=_text(form, "description", 500),
                effective=parse_local(form.get("effective"), required=False,
                                      label="tidpunkt för beslutet"),
                underlag=refs, findings=findings, codes=codes, info=info,
                installning=installning)


# ---------------------------------------------------------------- the resource

def problem_ref(cond: dict) -> dict:
    return {"type": "Condition",
            "identifier": {"system": CDR_CONDITION_SYSTEM, "value": cond["id"],
                           "assigner": {"display": CONDITION_CDR}},
            "display": cond["display"]}


def body(patient: str, actor, *, ci_id: str, encounter: str, f: Form, labels: dict,
         conditions: list[dict]) -> dict:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out = {
        "resourceType": "ClinicalImpression",
        "id": ci_id,
        "meta": {"profile": [PROFILE]},
        "status": "completed",
        "subject": {"reference": f"Patient/{patient}"},
        "encounter": {"reference": f"Encounter/{encounter}"},
        "effectiveDateTime": f.effective or now,
        "date": now,
        "performer": {"reference": f"Practitioner/{actor.user_guid}", "display": actor.display},
        "summary": f.summary,
    }
    if f.description:
        out["description"] = f.description
    if f.underlag:
        out["supportingInfo"] = [dict({"reference": r},
                                      **({"display": labels[r]} if labels.get(r) else {}))
                                 for r in f.underlag]
    if f.findings:
        out["finding"] = [{"item": {"reference": {"reference": r}}, "basis": b}
                          for r, b in f.findings.items()]
    if conditions:
        out["problem"] = [problem_ref(c) for c in conditions]
    set_patient_info(out, f.info, f.installning)
    return out


def set_patient_info(resource: dict, info: str, installning: str) -> None:
    ext = [e for e in resource.get("extension") or [] if e.get("url") != PATINFO_EXT]
    if info:
        inner = [{"url": "lamnadInformation", "valueMarkdown": info}]
        if installning:
            inner.append({"url": "patientensInstallning", "valueMarkdown": installning})
        ext.append({"url": PATINFO_EXT, "extension": inner})
    if ext:
        resource["extension"] = ext
    else:
        resource.pop("extension", None)


def patient_info(resource: dict) -> tuple[str, str]:
    for e in resource.get("extension") or []:
        if e.get("url") == PATINFO_EXT:
            vals = {x.get("url"): x.get("valueMarkdown") or "" for x in e.get("extension") or []}
            return vals.get("lamnadInformation", ""), vals.get("patientensInstallning", "")
    return "", ""


def is_decision(resource: dict) -> bool:
    return PROFILE in (((resource or {}).get("meta") or {}).get("profile") or [])


def cited_refs(resource: dict) -> set[str]:
    """Every version-specific ref a decision rests on (supportingInfo + finding)."""
    out = set()
    for s in resource.get("supportingInfo") or []:
        if isinstance(s, dict) and s.get("reference"):
            out.add(s["reference"])
    for fi in resource.get("finding") or []:
        r = (((fi or {}).get("item") or {}).get("reference") or {}).get("reference")
        if r:
            out.add(r)
    return out


def view(resource: dict) -> dict:
    """What the page shows of one decision version."""
    info, inst = patient_info(resource)
    findings = {}
    for fi in resource.get("finding") or []:
        r = (((fi or {}).get("item") or {}).get("reference") or {}).get("reference")
        if r:
            findings[r] = fi.get("basis") or ""
    return {
        "text": resource.get("summary") or "",
        "description": resource.get("description") or "",
        "start": resource.get("effectiveDateTime"), "end": None,
        "underlag": [{"ref": s.get("reference"), "display": s.get("display") or "",
                      "finding": findings.get(s.get("reference"), "")}
                     for s in resource.get("supportingInfo") or [] if isinstance(s, dict)],
        "problems": [{"guid": ((p.get("identifier") or {}).get("value")),
                      "cdr": (((p.get("identifier") or {}).get("assigner") or {})
                              .get("display")),
                      "display": p.get("display") or ""}
                     for p in resource.get("problem") or [] if isinstance(p, dict)],
        "info": info, "installning": inst,
    }


# ---------------------------------------------------------------- icd11

def _base(name: str) -> str:
    base = (current_app.config.get(name) or "").strip().rstrip("/")
    if not base:
        raise DecisionError(503, "not_configured", (
            f"{name} är inte satt i dashboard.pdhc, så "
            + ("diagnoser kan inte sättas från beslutet (icd11.pdhc)."
               if name == ICD11_CONFIG else "beställningar kan inte göras eller visas "
               "(request.pdhc).")))
    return base


def _detail(r) -> str:
    try:
        b = r.json()
        if isinstance(b, dict):
            if b.get("issue"):
                return str(((b["issue"][0].get("details") or {}).get("text")) or "")[:300]
            return str(b.get("message") or b.get("code") or "")[:300]
    except Exception:  # noqa: BLE001
        pass
    return ""


def validate_codes(codes: list[str]) -> dict:
    """code -> label, asking icd11's preview (the same pipeline as its commit).
    Every code is checked BEFORE the first Condition is written."""
    if not codes:
        return {}
    base, token = _base(ICD11_CONFIG), bearer()
    out = {}
    for c in codes:
        try:
            r = requests.get(f"{base}/api/v1/validate", params={"code": c},
                             headers={"Accept": "application/json",
                                      "Authorization": f"Bearer {token}"},
                             timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException:
            raise DecisionError(503, "icd11", "icd11.pdhc svarade inte; inget sparades.")
        if r.status_code == 422:
            raise DecisionError(422, "icd11_code", f"ICD-11-koden {c} godtogs inte: "
                                f"{_detail(r) or 'okänd kod'}. Inget sparades.")
        if r.status_code != 200:
            raise DecisionError(503 if r.status_code >= 500 else 502, "icd11",
                                f"icd11.pdhc kunde inte pröva koden {c} ({r.status_code}"
                                f"{': ' + _detail(r) if _detail(r) else ''}); inget sparades.")
        try:
            out[c] = str((r.json() or {}).get("label") or c)
        except ValueError:
            out[c] = c
    return out


def create_condition(code: str, *, patient: str, patient_unit: str, onset: str,
                     ci_id: str, encounter: str) -> dict:
    """POST icd11 /api/v1/episodes with the professional's bearer; the
    Condition is written to cdr2 naming this decision and its encounter."""
    base, token = _base(ICD11_CONFIG), bearer()
    try:
        r = requests.post(f"{base}/api/v1/episodes",
                          json={"code": code, "patient_guid": patient,
                                "patient_org_guid": patient_unit, "onset_at": onset,
                                "clinical_impression_guid": ci_id,
                                "decision_encounter_guid": encounter},
                          headers={"Accept": "application/json",
                                   "Authorization": f"Bearer {token}"},
                          timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        raise DecisionError(503, "icd11", f"icd11.pdhc svarade inte för koden {code}.")
    if r.status_code != 201:
        raise DecisionError(502, "icd11", f"icd11.pdhc nekade diagnosen {code} "
                            f"({r.status_code}{': ' + _detail(r) if _detail(r) else ''}).")
    try:
        c = r.json()
        cid = str(c["id"])
        coding = ((c.get("code") or {}).get("coding") or [{}])[0]
        version = int((c.get("meta") or {}).get("versionId") or 1)
    except (ValueError, KeyError, TypeError):
        raise DecisionError(502, "icd11", f"icd11.pdhc gav ett oväntat svar för {code}.")
    label = (c.get("code") or {}).get("text") or coding.get("display") or code
    return {"id": cid, "version": version,
            "display": f"{label} ({coding.get('code') or code})"}


# ---------------------------------------------------------------- request

def _request_headers() -> dict:
    # request.pdhc takes the person's SSO bearer on X-API-Key (its documented
    # door, as the extract and dashboard use it); no service key exists.
    return {"Accept": "application/json", "X-API-Key": bearer() or ""}


def create_order(*, patient: str, plan_definition_guid: str, encounter: str, ci_ref: str,
                 reason: str, notes: str, requesting_unit: Optional[str]) -> dict:
    base = _base(REQUEST_CONFIG)
    payload = {"patient_guid": patient, "plan_definition_guid": plan_definition_guid,
               "encounter_guid": encounter, "supporting_info": [ci_ref],
               "reason": [{"concept": {"text": reason}}]}
    if notes:
        payload["notes"] = notes
    if requesting_unit:
        payload["requesting_org_guid"] = requesting_unit
    try:
        r = requests.post(f"{base}/api/v1/ServiceRequest", json=payload,
                          headers=_request_headers(), timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        raise DecisionError(503, "request", "request.pdhc svarade inte; ingen beställning "
                            "gjordes.")
    if r.status_code != 201:
        raise DecisionError(r.status_code if r.status_code in (400, 403, 404, 409, 422)
                            else 502, "request",
                            f"request.pdhc nekade beställningen ({r.status_code}"
                            f"{': ' + _detail(r) if _detail(r) else ''}).")
    try:
        out = r.json()
        str(out["guid"])
    except (ValueError, KeyError, TypeError):
        raise DecisionError(502, "request", "request.pdhc gav ett oväntat svar.")
    return out


@dataclass
class Orders:
    by_decision: dict = field(default_factory=dict)   # ci id -> [order dicts]
    error: str = ""


def orders_citing_decisions(patient: str) -> Orders:
    """Every order of the patient whose supportingInfo names a
    ClinicalImpression, grouped by decision id. Never raises: the page shows
    the error instead."""
    out = Orders()
    try:
        base = _base(REQUEST_CONFIG)
    except DecisionError as e:
        out.error = e.message
        return out
    try:
        r = requests.get(f"{base}/api/v1/patients/{patient}/ServiceRequest",
                         params={"supporting-info": "ClinicalImpression"},
                         headers=_request_headers(), timeout=TIMEOUT, allow_redirects=False)
        body_ = r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        body_ = None
    if not isinstance(body_, dict) or not isinstance(body_.get("items"), list):
        out.error = ("Beställningar gjorda från beslut kunde inte hämtas från request.pdhc "
                     "just nu.")
        return out
    for sr in body_["items"]:
        if not isinstance(sr, dict):
            continue
        for ref in sr.get("supporting_info") or []:
            m = re.match(r"^ClinicalImpression/([0-9a-fA-F-]{36})(?:/_history/(\d+))?$",
                         str(ref))
            if m:
                out.by_decision.setdefault(m.group(1).lower(), []).append({
                    "guid": sr.get("guid"), "status": sr.get("status"),
                    "title": ((sr.get("plan_definition_snapshot") or {}).get("title")
                              or sr.get("plan_definition_title") or ""),
                    "created_at": sr.get("created_at"),
                    "decision_version": int(m.group(2)) if m.group(2) else None,
                    # #1093: the vårdplan the order is bound to (request binds every
                    # ServiceRequest to a CarePlan). None when request does not
                    # expose it yet — the template then shows no plan-länk.
                    "care_plan_guid": (str(sr.get("care_plan_guid")).strip().lower()
                                       if sr.get("care_plan_guid") else None),
                    "requester": sr.get("requester_user_name") or ""})
    return out


def plan_definitions() -> tuple[list[dict], str]:
    """(PlanDefinitions to order from, error) via request's proxy."""
    try:
        base = _base(REQUEST_CONFIG)
    except DecisionError as e:
        return [], e.message
    try:
        r = requests.get(f"{base}/api/v1/PlanDefinition", headers=_request_headers(),
                         timeout=TIMEOUT, allow_redirects=False)
        data = r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        data = None
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return [], "Beställningsmallarna kunde inte hämtas; ange mallens id."
    out = []
    for p in items:
        if not isinstance(p, dict):
            continue
        g = p.get("guid") or p.get("id")
        if not g:
            continue
        title = p.get("title") or p.get("name") or g
        out.append({"guid": str(g), "title": f"{title}"
                    + (f" {p['version']}" if p.get("version") else "")})
    out.sort(key=lambda x: x["title"].lower())
    return out, ""


def new_id() -> str:
    return str(uuid.uuid4())
