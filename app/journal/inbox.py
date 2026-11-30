"""Functional addresses and the inbox (#1065 step 9, plan §8.2).

An ADDRESS is (the unit a note is written at, a care role): @läkare,
@sjuksköterska, @övrig vårdpersonal (sso's role register, zone care). The
writer ticks addresses on the note form; each becomes one append-only
`journal_recipient` row in the same commit as the note's `skapad` event
(service._record). A copy is a NOTIFICATION, not a task (C2): no owner, no
escalation.

THE INBOX of a person is every address matching one of their CURRENT
affiliations (`affiliations[].care_unit_guid` + `role`), newest first. So a
person who loses an affiliation stops seeing its addresses, and a new member
of the unit sees what is addressed there. Own posts are left out.

WHAT IT SHOWS — header data only (C6): patient (name from eps's roster, else
"namn okänt"; never a personnummer), kind of post, sender, time, address, and
my status. NEVER journal text: the text is read on the journal page, which
applies D9, spärr and the PDL log as always.

SPÄRR PER ROW, per reader: eps care-access-check with the reader's
affiliation unit as reader and the post's unit as author, with the person's
own bearer. FAIL CLOSED: a row whose check is refused or cannot be made is
hidden and COUNTED by reason, never shown.

STATUS is computed from `inbox_event` (read, acknowledged), one row per
(person, post version, event); nothing is overwritten.

THE LOG (plan §8.2): listing = one dashboard_audit row WITHOUT a patient,
with the counts and the recipient ids shown; read/acknowledged = the
inbox_event row plus a dashboard_audit row for that patient.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from app.journal import care_access
from app.journal.access import affiliations, is_su
from app.journal.models import (ADDRESS_ROLES, ADDRESS_SV, INBOX_EVENT_SV, InboxEvent,
                                JournalEvent, JournalRecipient, db)

#: how many addressed posts one inbox load considers (newest first)
MAX_ROWS = 200
KIND_SV = {None: "Journalanteckning", "vardplan": "Vårdplansnotering",
           "beslut": "Medicinskt beslut"}
#: C7: the inbox is the START PAGE for these roles; others reach it by the link
START_PAGE_ROLES = ("doctor", "nurse")


class InboxError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


def my_addresses(blob) -> list[dict]:
    """The (unit, role) pairs this person receives on: their affiliations
    whose role is an address role."""
    return [a for a in affiliations(blob) if a["role"] in ADDRESS_ROLES]


def wants_inbox_start(blob) -> bool:
    """C7: läkare and sjuksköterska land in the inbox; an SU does not (an SU
    is addressed by nothing)."""
    return not is_su(blob) and any(a["role"] in START_PAGE_ROLES for a in affiliations(blob))


def _candidates(blob) -> list[tuple[JournalRecipient, dict]]:
    affs = my_addresses(blob)
    if not affs:
        return []
    me = str((blob or {}).get("user_guid") or "")
    cond = or_(*[and_(JournalRecipient.care_unit_guid == a["care_unit_guid"],
                      JournalRecipient.role == a["role"]) for a in affs])
    rows = (JournalRecipient.query.filter(cond, JournalRecipient.sender_user_guid != me)
            .order_by(JournalRecipient.created_at.desc(), JournalRecipient.guid.asc())
            .limit(MAX_ROWS).all())
    by_pair = {(a["care_unit_guid"], a["role"]): a for a in affs}
    return [(r, by_pair[(r.care_unit_guid, r.role)]) for r in rows]


def _spar_ok(r: JournalRecipient, aff: dict, cache: dict) -> tuple[bool, str]:
    key = (r.patient_guid, aff["care_unit_guid"], r.care_unit_guid)
    if key not in cache:
        try:
            acc = care_access.check(r.patient_guid, reader_unit=aff["care_unit_guid"],
                                    reader_org=aff.get("care_organisation_guid"),
                                    author_unit=r.care_unit_guid, author_org=None)
            cache[key] = (acc.allowed, "" if acc.allowed else acc.message)
        except care_access.PatientNotFound:
            cache[key] = (False, "Patienten finns inte i patientregistret (eps).")
        except care_access.Undetermined:
            cache[key] = (False, care_access.MSG_UNDETERMINED)
    return cache[key]


def _status(user: str, refs: list[str]) -> dict:
    out: dict = {}
    if not refs:
        return out
    for e in InboxEvent.query.filter(InboxEvent.user_guid == user,
                                     InboxEvent.post_ref.in_(refs)).all():
        out.setdefault(e.post_ref, {})[e.event] = e.recorded_at
    return out


def _voided(post_ids: list[str]) -> set:
    if not post_ids:
        return set()
    return {e.target_id for e in JournalEvent.query.filter(
        JournalEvent.target_id.in_(post_ids),
        JournalEvent.activity.in_(("makulerad", "felregistrerad"))).all()}


@dataclass
class Inbox:
    rows: list = field(default_factory=list)
    hidden: dict = field(default_factory=dict)        # message -> count
    addresses: list = field(default_factory=list)     # [{unit_name, role_sv}]
    names_complete: bool = True
    unread: int = 0
    truncated: bool = False


def load(blob, *, with_names: bool = True) -> Inbox:
    """The person's inbox, spärr checked per row. No journal text."""
    from app.vidimering.service import _names
    box = Inbox(addresses=[{"unit_name": a["care_unit_name"], "role": a["role"],
                            "role_sv": ADDRESS_SV[a["role"]]} for a in my_addresses(blob)])
    cands = _candidates(blob)
    box.truncated = len(cands) >= MAX_ROWS
    cache: dict = {}
    visible = []
    for r, aff in cands:
        ok, why = _spar_ok(r, aff, cache)
        if ok:
            visible.append((r, aff))
        else:
            box.hidden[why] = box.hidden.get(why, 0) + 1
    me = str((blob or {}).get("user_guid") or "")
    st = _status(me, [r.post_ref for r, _ in visible])
    voided = _voided(sorted({r.post_id for r, _ in visible}))
    names: dict = {}
    if with_names and visible:
        names, box.names_complete = _names(sorted({r.care_unit_guid for r, _ in visible}))
    for r, aff in visible:
        s = st.get(r.post_ref, {})
        row = {"guid": r.guid, "patient_guid": r.patient_guid,
               "patient_name": names.get(r.patient_guid.lower()) or "namn okänt",
               "kind_sv": KIND_SV.get(r.post_kind, "Journalpost"), "post_id": r.post_id,
               "post_ref": r.post_ref, "sender": r.sender_display or r.sender_user_guid,
               "sender_role_sv": ADDRESS_SV.get(r.sender_role, r.sender_role),
               "created_at": r.created_at, "address": f"@{ADDRESS_SV[r.role]}",
               "unit_name": r.care_unit_name or r.care_unit_guid,
               "read_at": s.get("read"), "acknowledged_at": s.get("acknowledged"),
               "voided": r.post_id in voided,
               # D9: the journal opens for läkare and sjuksköterska only
               "may_open": aff["role"] in ("doctor", "nurse")}
        row["status_sv"] = ("kvitterad" if row["acknowledged_at"] else
                            "läst" if row["read_at"] else "oläst")
        if not row["read_at"] and not row["acknowledged_at"]:
            box.unread += 1
        box.rows.append(row)
    return box


def mark(blob, recipient_guid: str, event: str, *, session_id: Optional[str] = None,
         opening: bool = False) -> tuple[JournalRecipient, bool]:
    """Record `event` (read | acknowledged) by this person on an addressed
    post. Only on an address that reaches them NOW and whose spärr check
    passes. `opening`: the person is about to open the post on the journal
    page, which D9 allows only läkare and sjuksköterskor. Returns
    (recipient, new) — marking twice is not an error."""
    if event not in INBOX_EVENT_SV:
        raise InboxError(400, "event", "Okänd markering.")
    r = db.session.get(JournalRecipient, recipient_guid)
    affs = {(a["care_unit_guid"], a["role"]): a for a in my_addresses(blob)}
    aff = affs.get((r.care_unit_guid, r.role)) if r is not None else None
    if r is None or aff is None:
        raise InboxError(404, "no_address", "Posten är inte adresserad till dig.")
    if opening and aff["role"] not in START_PAGE_ROLES:
        raise InboxError(403, "wrong_role", (
            "Journalen öppnas av läkare och sjuksköterskor vid patientens vårdenhet (D9). "
            "Du kan markera posten som läst eller kvittera den i inkorgen."))
    ok, why = _spar_ok(r, aff, {})
    if not ok:
        raise InboxError(403, "care_access", why)
    me = str((blob or {}).get("user_guid") or "")
    if InboxEvent.query.filter_by(user_guid=me, post_ref=r.post_ref, event=event).first():
        return r, False
    try:
        db.session.add(InboxEvent(user_guid=me, recipient_guid=r.guid, post_ref=r.post_ref,
                                  patient_guid=r.patient_guid, event=event,
                                  care_unit_guid=aff["care_unit_guid"], role=aff["role"],
                                  session_id=session_id))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return r, False
    return r, True
