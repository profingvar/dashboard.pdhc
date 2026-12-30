"""Machine-derived note signals (T-0023): the one place dashboard knows them.

cdr1 reads a Clinical Note with fixed rules and stores coded Observations
(c201..c206: "Red Flag Mentioned: true", ...) for analysis in cdr2. Nobody in
care entered or checked them, so dashboard never shows them as results and
never asks anyone to vidimera them. The note itself is shown and vidimerad.

Pure functions, no I/O.
"""
from __future__ import annotations

from app.services import clinical_note

SOURCE = "cdr.pdhc/note_extract"
TAG_SYSTEM = "urn:pdhc:tag:derived"
TAG_CODE = "note-extract-v1"
CONCEPT_GUIDS = frozenset(
    f"00000000-0000-4000-8000-00000000c20{n}" for n in range(1, 7))


def has_tag(res) -> bool:
    meta = res.get("meta") if isinstance(res, dict) else None
    tags = meta.get("tag") if isinstance(meta, dict) else None
    return any(isinstance(t, dict) and t.get("system") == TAG_SYSTEM
               and t.get("code") == TAG_CODE
               for t in (tags if isinstance(tags, list) else []))


def has_source(res) -> bool:
    """`meta.source` is `<source>|<request id>`. cdr1 stamps it on every write,
    over whatever the sender put there, so unlike the tag it can be trusted."""
    meta = res.get("meta") if isinstance(res, dict) else None
    source = meta.get("source") if isinstance(meta, dict) else None
    return isinstance(source, str) and source.startswith(f"{SOURCE}|")


def is_derived_concept(res) -> bool:
    code = res.get("code") if isinstance(res, dict) else None
    codings = code.get("coding") if isinstance(code, dict) else None
    return any(
        isinstance(c, dict) and str(c.get("code") or "").strip().lower() in CONCEPT_GUIDS
        for c in (codings if isinstance(codings, list) else []))


def is_derived(res) -> bool:
    """A FHIR Observation, for the care views. The concept counts too: the copy
    in cdr2 has neither the tag nor cdr1's `source`. The tag alone never does:
    any sender can set it, and hiding an ordinary result would lose care data.
    A Clinical Note is never derived."""
    if not isinstance(res, dict) or clinical_note.is_clinical_note(res):
        return False
    return has_source(res) or is_derived_concept(res)


def is_derived_event(event: dict, res) -> bool:
    """A change-feed event and the version it names, for vidimering. The event's
    `source` is set by cdr1 and decides; the resource is asked only without one."""
    source = event.get("source")
    if source is not None:
        return source == SOURCE
    if clinical_note.is_clinical_note(res):
        return False
    return has_source(res) or (has_tag(res) and is_derived_concept(res))


def is_derived_point(point) -> bool:
    """A cdr1 series point, summary row or observation detail. The first two
    carry no `source` and no tag, only the stored code."""
    if not isinstance(point, dict):
        return False
    tail = str(point.get("code") or "").strip().lower().rsplit("/", 1)[-1]
    return tail in CONCEPT_GUIDS or is_derived(point.get("raw_fhir"))


def without_derived(points: list) -> list:
    return [p for p in points if not is_derived_point(p)]
