"""The vidimering sync: cdr1's change feed -> journal_task (#1056).

One task per (observation id, version) — never two (unique focus_ref, and the
event and the cursor advance commit together, so a crash re-reads the event
and finds its task already there).

Per Observation event, the VERSION it names is read (vread) and:

  final / amended / corrected   a task for that version, unless one exists;
                                open tasks for OLDER versions of the same
                                result are cancelled `superseded`, pointing at
                                the new one (never deleted). A new version of
                                an already vidimerad result therefore gets a
                                NEW task (plan: "ny version ger ny vidimering").
  entered-in-error              open tasks of older versions cancelled
                                `entered_in_error`; no new task
  preliminary                   nothing (not a result to vidimera yet)

Skipped and counted: patient-generated observations (data_origin
`patient_generated` — those are reviewed by care through #1044, not
vidimerad; plan §3). EXCEPT a Clinical Note (T-0014, operator 2026-12-30):
every note is vidimerad, whoever wrote it, ordered or not, also one from the
patient app. A spontaneous note has no orderer, so it goes to the unit's list.

Also skipped, as `derived_analytics` (T-0023): the coded signals cdr1 derives
from a note by fixed rules. The note is vidimerad, not what a machine read out
of it. The event's `source` (set by cdr1) decides: `cdr.pdhc/note_extract` is
skipped, any other source is not, whatever tag the sender put on the result.
Only an event without `source` is judged by its resource: `meta.source`, or the
tag `note-extract-v1` together with one of the derived concepts.

WHO OWNS THE TASK (D6), and where each comes from:

  owner_user_guid  the orderer: the event's `requester_user_guid` (cdr1's
                   clinical_context.requester_user_guid = request.pdhc's
                   ServiceRequest.requester_user_guid, forwarded by gateway),
                   else the resource's `urn:pdhc:fhir:extension:requester`
                   extension (gateway writes the same value there, with the
                   orderer's name as display)
  unit_guid        the patient's care unit at order time: the event's
                   `patient_org_guid` (observation.patient_org_guid, #809) —
                   never `org_guid`, which is the PERFORMER (#768)

A Clinical Note whose event names no unit takes the unit of the patient's
latest task, so that it reaches a list instead of being unrouted.

A value missing on a correction is taken from the result's earlier task (a
correction does not change who ordered it or where).

THE CURSOR. A missing cursor is NOT read as "start from 0": the operator
initialises it once, `flask sync-vidimering --init-at-head` (results from
before the journal existed make no tasks) or `--from-start`. Until then the
worklist says the sync is not started.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.journal.models import (TASK_OBSERVATION_STATUSES, JournalTask, VidimeringCursor, db)
from app.services import clinical_note, note_extract
from app.vidimering import feed

FEED = "cdr1"
REQUESTER_EXT = "urn:pdhc:fhir:extension:requester"
PAGE_MAX = 500


class NotInitialised(Exception):
    pass


@dataclass
class SyncResult:
    seen: int = 0
    created: int = 0
    superseded: int = 0
    cancelled_eie: int = 0
    skipped: dict = field(default_factory=dict)
    cursor_from: int = 0
    cursor_to: int = 0
    more: bool = False
    error: Optional[str] = None

    def skip(self, why: str):
        self.skipped[why] = self.skipped.get(why, 0) + 1


def _now():
    return datetime.now(timezone.utc)


def cursor() -> Optional[VidimeringCursor]:
    return db.session.get(VidimeringCursor, FEED)


def head_seq() -> int:
    """The newest seq in the feed, by paging (no vread, no task)."""
    since = 0
    while True:
        evs = feed.events(since, 1000)
        if not evs:
            return since
        since = evs[-1]["seq"]


def initialise(how: str) -> VidimeringCursor:
    if how not in ("from_start", "at_head"):
        raise ValueError(f"unknown start: {how}")
    if cursor() is not None:
        raise ValueError("the vidimering cursor is already initialised")
    seq = 0 if how == "from_start" else head_seq()
    c = VidimeringCursor(feed=FEED, seq=seq, initialised_as=how, updated_at=_now())
    db.session.add(c)
    db.session.commit()
    return c


def _advance(seq: int) -> None:
    # Never backwards: a concurrent run (cron + worklist) that got further wins.
    db.session.execute(update(VidimeringCursor)
                       .where(VidimeringCursor.feed == FEED, VidimeringCursor.seq < seq)
                       .values(seq=seq, updated_at=_now()))


# ---------------------------------------------------------------- the resource

def _text(cc) -> str:
    cc = cc if isinstance(cc, dict) else {}
    if cc.get("text"):
        return str(cc["text"])
    for c in cc.get("coding") or []:
        if isinstance(c, dict) and (c.get("display") or c.get("code")):
            return str(c.get("display") or c.get("code"))
    return ""


def snapshot(res: dict) -> dict:
    """What the worklist shows of one version. Never an identifier."""
    vq = res.get("valueQuantity") if isinstance(res.get("valueQuantity"), dict) else None
    value, unit, text = None, None, None
    if vq is not None:
        value, unit = vq.get("value"), vq.get("unit") or vq.get("code")
    elif res.get("valueString") is not None:
        text = str(res.get("valueString"))[:200]
    elif isinstance(res.get("valueCodeableConcept"), dict):
        text = _text(res["valueCodeableConcept"])[:200]
    note = clinical_note.describe(res)
    if note is not None:
        # `term` and `text` stay short and generic: they also reach the Task
        # API and the decision form. The note itself is under `note`.
        return {"term": clinical_note.CONCEPT_NAME, "value": None, "unit": None,
                "text": text, "effective": res.get("effectiveDateTime") or res.get("issued"),
                "note": {"header": note["header"], "text": str(res.get("valueString") or ""),
                         "origin": note["origin"], "care_plan_guid": note["care_plan_guid"],
                         "author": (note["author"] or {}).get("display")}}
    return {"term": _text(res.get("code"))[:200] or "okänd term",
            "value": value if isinstance(value, (int, float)) and not isinstance(value, bool)
            else None,
            "unit": str(unit)[:40] if unit else None, "text": text,
            "effective": res.get("effectiveDateTime") or res.get("issued")}


def _requester(res: dict) -> tuple[Optional[str], Optional[str]]:
    for ext in res.get("extension") or []:
        if isinstance(ext, dict) and ext.get("url") == REQUESTER_EXT:
            ref = ext.get("valueReference") or {}
            r = str(ref.get("reference") or "")
            if r.startswith("Practitioner/") and len(r) > len("Practitioner/"):
                return r.split("/", 1)[1][:128], (ref.get("display") or None)
    return None, None


# ---------------------------------------------------------------- one event

def _open_older(oid: str, version: int) -> list[JournalTask]:
    return (JournalTask.query.filter(JournalTask.focus_id == oid,
                                     JournalTask.status == "requested",
                                     JournalTask.focus_version < version).all())


def _cancel(tasks, reason: str, by: Optional[str]) -> int:
    n = 0
    for t in tasks:
        res = db.session.execute(
            update(JournalTask).where(JournalTask.guid == t.guid,
                                      JournalTask.status == "requested")
            .values(status="cancelled", status_reason=reason,
                    superseded_by_task_guid=by, last_modified=_now()))
        n += res.rowcount or 0
    return n


def _process(ev: dict, out: SyncResult) -> None:
    oid = str(ev.get("resource_guid") or "")
    try:
        version = int(ev.get("version_id"))
    except (TypeError, ValueError):
        out.skip("event_without_version")
        return
    if ev.get("resource_type") != "Observation" or not oid or version < 1:
        out.skip("not_an_observation")
        return
    if ev.get("source") == note_extract.SOURCE:       # set by cdr1 itself
        out.skip("derived_analytics")
        return
    res = feed.vread(oid, version)
    is_note = clinical_note.is_clinical_note(res)
    if note_extract.is_derived_event(ev, res):        # an event without `source`
        out.skip("derived_analytics")
        return
    if ev.get("data_origin") == "patient_generated" and not is_note:
        out.skip("patient_generated")
        return
    if res is None:
        out.skip("version_not_in_cdr1")
        return
    status = res.get("status")
    ref = f"Observation/{oid}/_history/{version}"
    if status in TASK_OBSERVATION_STATUSES:
        if JournalTask.query.filter_by(focus_ref=ref).first() is not None:
            out.skip("task_exists")
            return
        earlier = (JournalTask.query.filter(JournalTask.focus_id == oid)
                   .order_by(JournalTask.focus_version.desc()).first())
        ext_who, ext_name = _requester(res)
        owner = ev.get("requester_user_guid") or ext_who or (
            earlier.owner_user_guid if earlier else None)
        owner_name = ext_name or (earlier.owner_display if earlier and
                                  earlier.owner_user_guid == owner else None)
        unit = ev.get("patient_org_guid") or (earlier.unit_guid if earlier else None)
        patient = str(ev.get("patient_guid") or
                      str((res.get("subject") or {}).get("reference") or "").split("/")[-1])
        if is_note and not unit:
            known = (JournalTask.query.filter(JournalTask.patient_guid == patient,
                                              JournalTask.unit_guid.isnot(None))
                     .order_by(JournalTask.authored_on.desc()).first())
            unit = known.unit_guid if known else None
        t = JournalTask(
            status="requested", focus_id=oid, focus_version=version, focus_ref=ref,
            observation_status=status, patient_guid=patient,
            owner_user_guid=str(owner).lower()[:128] if owner else None,
            owner_display=str(owner_name)[:256] if owner_name else None,
            unit_guid=str(unit).lower()[:36] if unit else None,
            service_request_guid=ev.get("service_request_guid") or None,
            feed_seq=ev["seq"], snapshot=snapshot(res),
            # Not judged yet = sorted as if abnormal, until dashboard answers.
            priority="urgent", limit_state="pending",
            authored_on=_now(), last_modified=_now())
        db.session.add(t)
        db.session.flush()
        out.created += 1
        out.superseded += _cancel(_open_older(oid, version), "superseded", t.guid)
    elif status == "entered-in-error":
        out.cancelled_eie += _cancel(_open_older(oid, version + 1), "entered_in_error", None)
    else:
        out.skip(f"status_{status}")


def run(max_events: int = 200) -> SyncResult:
    """Read at most `max_events` feed events past the cursor. Each event and
    its cursor step commit together. Raises NotInitialised; a cdr1 failure
    stops the run where it is and is returned in `.error`."""
    c = cursor()
    if c is None:
        raise NotInitialised()
    out = SyncResult(cursor_from=c.seq, cursor_to=c.seq)
    since = c.seq
    left = max(1, int(max_events))
    while left > 0:
        try:
            evs = feed.events(since, min(left, PAGE_MAX))
        except feed.FeedError as e:
            out.error = str(e)
            break
        if not evs:
            break
        for ev in evs:
            out.seen += 1
            try:
                _process(ev, out)
                _advance(ev["seq"])
                db.session.commit()
            except IntegrityError:
                # the same version, made by a concurrent run: already done
                db.session.rollback()
                out.skip("task_exists")
                _advance(ev["seq"])
                db.session.commit()
            except feed.FeedError as e:
                db.session.rollback()
                out.error = str(e)
                return _finish(out)
            since = ev["seq"]
            out.cursor_to = since
        left -= len(evs)
        if len(evs) < min(left + len(evs), PAGE_MAX):
            break
    else:
        out.more = True
    return _finish(out)


def _finish(out: SyncResult) -> SyncResult:
    db.session.expire_all()
    return out
