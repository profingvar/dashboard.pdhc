"""Functional addresses and the inbox (#1065 step 9, plan §8.2).

An ADDRESS is (the unit a note is written at, a care role): @läkare,
@sjuksköterska, @övrig vårdpersonal and any other care role in sso's role
register (C3, read by app/journal/address_roles.py). A role beyond läkare and
sjuksköterska gets inbox notifications only — the journal opens for those
two (D9). The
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

from app.journal import address_roles, care_access
from app.journal.access import affiliations, is_su
from app.journal.models import (INBOX_EVENT_SV, InboxEvent, JournalEvent, JournalRecipient,
                                UserPreference, db)

#: how many addressed posts one inbox load considers (newest first)
MAX_ROWS = 200
KIND_SV = {None: "Journalanteckning", "vardplan": "Vårdplansnotering",
           "beslut": "Medicinskt beslut"}
#: C7: the inbox is ALWAYS the start page for these roles; for another care
#: role it is the person's own choice (UserPreference.inbox_start)
START_PAGE_ROLES = ("doctor", "nurse")


class InboxError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


def my_addresses(blob) -> list[dict]:
    """The (unit, role) pairs this person receives on: their affiliations
    whose role is a care role in sso's register (C3)."""
    affs = affiliations(blob)
    if not affs:
        return []
    codes = address_roles.codes()
    return [a for a in affs if a["role"] in codes]


def inbox_start_fixed(blob) -> bool:
    """C7: läkare and sjuksköterska ALWAYS land in the inbox; an SU never (an
    SU is addressed by nothing)."""
    return not is_su(blob) and any(a["role"] in START_PAGE_ROLES for a in affiliations(blob))


def may_choose_start(blob) -> bool:
    """C7: another care role (one with an address, not läkare/sjuksköterska)
    may make the inbox their start page."""
    return not is_su(blob) and not inbox_start_fixed(blob) and bool(my_addresses(blob))


def chosen_start(blob) -> bool:
    me = str((blob or {}).get("user_guid") or "")
    if not me:
        return False
    p = db.session.get(UserPreference, me)
    return bool(p and p.inbox_start)


def wants_inbox_start(blob) -> bool:
    """C7: the inbox is the start page for läkare and sjuksköterska, and for
    another care role who chose it (and still has an address)."""
    if is_su(blob):
        return False
    if inbox_start_fixed(blob):
        return True
    # the stored choice first: sso's register is asked only for someone who chose
    return chosen_start(blob) and bool(my_addresses(blob))


def set_inbox_start(blob, on: bool) -> bool:
    """Store the person's choice. Returns the previous value. Raises
    InboxError when the choice is not theirs to make."""
    if is_su(blob):
        raise InboxError(403, "su", "En systemadministratör har ingen inkorg som startsida.")
    if inbox_start_fixed(blob):
        raise InboxError(409, "fixed", "För läkare och sjuksköterskor är inkorgen alltid "
                         "startsidan (C7).")
    if not my_addresses(blob):
        raise InboxError(403, "no_address", "Du har ingen funktionsadress, och därför ingen "
                         "inkorg att ha som startsida.")
    me = str((blob or {}).get("user_guid") or "")
    p = db.session.get(UserPreference, me)
    before = bool(p and p.inbox_start)
    if p is None:
        p = UserPreference(user_guid=me, inbox_start=bool(on))
        db.session.add(p)
    else:
        p.inbox_start = bool(on)
    db.session.commit()
    return before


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
                            "role_sv": address_roles.label(a["role"])}
                           for a in my_addresses(blob)])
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
               "sender_role_sv": address_roles.label(r.sender_role),
               "created_at": r.created_at, "address": f"@{address_roles.label(r.role)}",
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
