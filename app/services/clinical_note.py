"""PDHC Clinical Note v1.0 (T-0014): the one place dashboard knows its shape.

A Clinical Note is a FHIR R5 Observation holding 1..1024 characters of free
text, a header (1..120) and an origin (`scheduled`: ordered in a CarePlan;
`spontaneous`: written unasked). The shape is shared by plan, request,
gateway, contract, cdr, provider and patientapp; change it there too.

Pure functions, no I/O. The text and the header are free text about a patient:
never put either in an exception, a log line or an audit row.
"""
from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import datetime, timezone

CONCEPT_GUID = "00000000-0000-4000-8000-00000000c101"
CONCEPT_NAME = "Clinical Note"
CONCEPT_SYSTEM = "https://plan.pdhc.se/concepts"
LOINC_SYSTEM = "http://loinc.org"
LOINC_CODE = "34109-9"
LOINC_DISPLAY = "Note"
CATEGORY_SYSTEM = "http://terminology.hl7.org/CodeSystem/observation-category"
CATEGORY_CODE = "clinical-note"
EXT_HEADER = "urn:pdhc:fhir:extension:clinical-note-header"
EXT_ORIGIN = "urn:pdhc:fhir:extension:note-origin"
EXT_AUTHOR_ORG = "urn:pdhc:fhir:extension:author-organization"
ORIGINS = ("scheduled", "spontaneous")
MAX_TEXT = 1024
MAX_HEADER = 120

_LOINC_SYSTEMS = (LOINC_SYSTEM, "https://termbank.pdhc.se/CodeSystem/loinc")
#: Every `code_canonical` cdr1 may have stored a note under: which one depends
#: on the producer's coding order and on cdr's canonicaliser. cdr1 matches the
#: column by equality, so all of them are asked for.
CANONICAL_CODES = tuple(
    [f"{s}/{CONCEPT_GUID}" for s in ("urn:pdhc:concept", CONCEPT_SYSTEM,
                                     "https://plan.pdhc.se/api/v1/concepts")]
    + [f"{s}/{LOINC_CODE}" for s in _LOINC_SYSTEMS])

_GUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


class NoteInvalid(ValueError):
    """`code` is machine-readable; the message is Swedish and holds no input."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ---------------------------------------------------------------- validation

def _has_control(value: str, allowed: str = "") -> bool:
    return any(unicodedata.category(c) == "Cc" and c not in allowed for c in value)


def clean_text(raw) -> str:
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise NoteInvalid("text_required", "Skriv anteckningens text.")
    if len(text) > MAX_TEXT:
        raise NoteInvalid("text_too_long", f"Texten är för lång: {len(text)} tecken "
                          f"(högst {MAX_TEXT}).")
    if _has_control(text, "\n\t"):
        raise NoteInvalid("text_invalid", "Texten innehåller otillåtna styrtecken.")
    return text


def clean_header(raw) -> str:
    """None (not sent) is the default header; an emptied field is an error."""
    if raw is None:
        return CONCEPT_NAME
    header = str(raw).strip()
    if not header:
        raise NoteInvalid("header_required", "Rubriken får inte vara tom.")
    if len(header) > MAX_HEADER:
        raise NoteInvalid("header_too_long", f"Rubriken är för lång: {len(header)} tecken "
                          f"(högst {MAX_HEADER}).")
    if _has_control(header):
        raise NoteInvalid("header_invalid", "Rubriken får inte innehålla radbrytningar "
                          "eller styrtecken.")
    return header


# ---------------------------------------------------------------- build

def build_observation(*, observation_guid: str | None = None, patient_guid: str,
                      care_plan_guid: str, text: str, header: str, author_guid: str,
                      author_name: str, unit_guid: str, unit_name: str | None) -> dict:
    """A SPONTANEOUS note written in dashboard. `text`/`header` are cleaned."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    org = {"reference": f"Organization/{unit_guid}", "type": "Organization",
           "identifier": {"value": unit_guid},
           **({"display": unit_name} if unit_name else {})}
    author = {"reference": f"Practitioner/{author_guid}", "type": "Practitioner",
              **({"display": author_name} if author_name else {})}
    return {
        "resourceType": "Observation",
        "id": observation_guid or str(uuid.uuid4()),
        "status": "final",
        "category": [{"coding": [{"system": CATEGORY_SYSTEM, "code": CATEGORY_CODE,
                                  "display": CONCEPT_NAME}]}],
        "code": {"coding": [
            {"system": CONCEPT_SYSTEM, "code": CONCEPT_GUID, "display": CONCEPT_NAME},
            {"system": LOINC_SYSTEM, "code": LOINC_CODE, "display": LOINC_DISPLAY}],
            "text": header},
        "subject": {"reference": f"Patient/{patient_guid}"},
        "basedOn": [{"reference": f"CarePlan/{care_plan_guid}"}],
        "effectiveDateTime": now,
        "issued": now,
        # The organisation first: readers take performer[0].identifier.value
        # as the producing organisation (spärr filters on it).
        "performer": [org, author],
        "valueString": text,
        "extension": [
            {"url": EXT_HEADER, "valueString": header},
            {"url": EXT_ORIGIN, "valueCode": "spontaneous"},
            {"url": EXT_AUTHOR_ORG, "valueReference": org}],
    }


# ---------------------------------------------------------------- read

def _dicts(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _codings(concept) -> list[dict]:
    return _dicts(concept.get("coding")) if isinstance(concept, dict) else []


def is_clinical_note(res) -> bool:
    """By the concept GUID alone. LOINC 34109-9 is a general "Note" that other
    producers may use for something else, so it does not make one."""
    if not isinstance(res, dict) or res.get("resourceType") != "Observation":
        return False
    return any(str(c.get("code") or "").strip().lower() == CONCEPT_GUID
               for c in _codings(res.get("code")))


def may_be_note_point(point: dict) -> bool:
    """For HIDING notes from a caller who may not read them, so it errs towards
    True. `point` is a cdr1 series point or observation detail: cdr1's own
    metadata, the resource, or the concept GUID in the stored code makes it a
    note. The general LOINC "Note" counts only when nothing can tell it apart."""
    raw = point.get("raw_fhir")
    if point.get("clinical_note") or is_clinical_note(raw):
        return True
    code = str(point.get("code") or "").strip().lower()
    if code.endswith(CONCEPT_GUID):
        return True
    return ("clinical_note" not in point and not raw
            and code in {c.lower() for c in CANONICAL_CODES})


def _ref_guid(ref) -> str | None:
    if not isinstance(ref, dict):
        return None
    ident = ref.get("identifier")
    for v in (ident.get("value") if isinstance(ident, dict) else None,
              str(ref.get("reference") or "").rsplit("/", 1)[-1]):
        if isinstance(v, str) and _GUID_RE.fullmatch(v):
            return v.lower()
    return None


def describe(res) -> dict | None:
    """The note's metadata, or None when `res` is not a note. The SAME keys as
    cdr1's `clinical_note` on a series point; what is not said is None."""
    if not is_clinical_note(res):
        return None
    header = origin = author = author_org = care_plan = None
    for e in _dicts(res.get("extension")):
        if e.get("url") == EXT_HEADER and isinstance(e.get("valueString"), str):
            header = header or e["valueString"].strip()
        elif e.get("url") == EXT_ORIGIN:
            v = e.get("valueCode") or e.get("valueString")
            origin = v if v in ORIGINS else origin
        elif e.get("url") == EXT_AUTHOR_ORG:
            author_org = _ref_guid(e.get("valueReference"))
    if not header and isinstance(res.get("code"), dict):
        header = str(res["code"].get("text") or "").strip()
    for p in _dicts(res.get("performer")):
        kind = p.get("type") or str(p.get("reference") or "").split("/")[0]
        if kind in ("Practitioner", "PractitionerRole", "Patient"):
            author = {"type": kind, "guid": _ref_guid(p), "display": p.get("display")}
            break
    for b in _dicts(res.get("basedOn")):
        parts = str(b.get("reference") or "").split("/")
        if b.get("type") == "CarePlan" or (len(parts) > 1 and parts[-2] == "CarePlan"):
            care_plan = care_plan or _ref_guid(b)
    return {"header": header or CONCEPT_NAME, "origin": origin, "author": author,
            "author_org_guid": author_org, "care_plan_guid": care_plan}
