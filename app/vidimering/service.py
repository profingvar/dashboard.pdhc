"""The worklist "Svar att vidimera" and the act of vidimering (#1056).

WHO SEES WHAT (D6, Rule 24):
  Mina      open tasks whose owner is me (I ordered the test)
  Enhetens  open tasks at a unit where I am affiliated as LÄKARE — the unit's
            list that every doctor on the unit sees. It includes tasks owned
            by an orderer: D6's "om beställaren är frånvarande" is not
            modelled as presence data, so the unit's doctors always see the
            unit's results and may vidimera them (D5). A SJUKSKÖTERSKA at the
            unit sees the unit's CLINICAL NOTES here, and only those (T-0014)
  SU        every open task, read only (an SU never vidimerar: D5 and the
            DB CHECK ck_jprov_su_actions)
Each row then passes eps care-access-check (spärr, #406) for the reader's
unit against the task's unit — FAIL CLOSED: a row whose spärr cannot be
checked is hidden and counted, never shown unchecked.

ORDER: abnormal OR not-yet-judged first (priority urgent), then oldest first.

WHO MAY VIDIMERA (D5): the orderer (beställaren), whatever their profession —
D5 names the orderer, not a role, and a nurse may order — or a LÄKARE
affiliated to the task's unit. A Clinical Note (T-0014) may also be vidimerad
by a SJUKSKÖTERSKA affiliated to the task's unit. Plus everything every journal act needs: the
patient gate (app/access, D9), the second factor (operator 2026-11-25), and
eps care-access-check.

THE ACT: one transaction writes a journal_provenance row (activity
`vidimerad`, agent type verifier, target the version-specific Observation,
basedOn the task) and moves the task requested -> completed with a
conditional UPDATE (status still `requested`), so two people pressing at once
give one vidimering and one refusal.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import requests
from flask import current_app
from sqlalchemy import and_, func, or_, update
from sqlalchemy.exc import IntegrityError

from app.journal.access import eps_base, affiliations, bearer, is_su
from app.journal import care_access, cdr, second_factor
from app.journal.service import Actor, JournalError, sv_time
from app.journal.models import (CANCEL_REASON_SV, JournalEvent, JournalTask, db)
from app.vidimering import limits, sync

MAX_ROWS = 200
#: dashboard is asked at most this many verdicts per worklist load
MAX_VERDICTS = 30
MAX_ROSTER_UNITS = 20
EPS_TIMEOUT = 8.0


def _now():
    return datetime.now(timezone.utc)


def _doctor_units(blob) -> set[str]:
    return {a["care_unit_guid"] for a in affiliations(blob) if a["role"] == "doctor"}


def _care_affs(blob) -> list[dict]:
    return [a for a in affiliations(blob) if a["role"] in ("doctor", "nurse")]


def is_note_task(task) -> bool:
    """A Clinical Note's task (T-0014): sync put the note in the snapshot."""
    return bool((task.snapshot or {}).get("note"))


def unit_list_condition(blob):
    """SQL for "on my units' list", or None when I have no such unit: every
    task at a unit where I am läkare, and the Clinical Notes at a unit where I
    am sjuksköterska. In SQL, not after the fetch: MAX_ROWS older results would
    otherwise push a nurse's notes out of the list. The start page's marker
    (app/journal/waiting) uses this same condition."""
    doctor = _doctor_units(blob)
    nurse = {a["care_unit_guid"] for a in _care_affs(blob)} - doctor
    unit, conds = func.lower(JournalTask.unit_guid), []
    if doctor:
        conds.append(unit.in_(sorted(doctor)))
    if nurse:
        conds.append(and_(unit.in_(sorted(nurse)),
                          JournalTask.snapshot["note"].as_string().isnot(None)))
    return or_(*conds) if conds else None


def _me(blob) -> str:
    return str((blob or {}).get("user_guid") or "").lower()


# ---------------------------------------------------------------- sync on open

@dataclass
class SyncNote:
    state: str            # ok | not_initialised | not_configured | failed
    created: int = 0
    message: str = ""


def sync_now() -> SyncNote:
    batch = int(current_app.config.get("VIDIMERING_SYNC_BATCH") or 200)
    try:
        res = sync.run(batch)
    except sync.NotInitialised:
        return SyncNote("not_initialised", message=(
            "Synkningen av nya svar från cdr1 är inte startad (driften kör "
            "`flask sync-vidimering --init-at-head` en gång). Listan visar bara redan "
            "registrerade uppgifter."))
    except cdr.NotConfigured as e:
        return SyncNote("not_configured", message=e.message)
    if res.error:
        return SyncNote("failed", res.created, (
            "Nya svar kunde inte hämtas från cdr1 just nu; listan kan sakna de senaste "
            "svaren. Försök igen om en stund."))
    return SyncNote("ok", res.created)


# ---------------------------------------------------------------- names (eps)

def _names(units: list[str]) -> tuple[dict, bool]:
    """patient guid -> name, from eps rosters of these units (the caller's
    own bearer; eps lets a professional read only their own units). Never a
    personnummer. (names, complete)"""
    base = eps_base()
    token = bearer()
    out, complete = {}, True
    if not base or not token:
        return out, False
    for u in units[:MAX_ROSTER_UNITS]:
        try:
            r = requests.get(f"{base}/api/v1/clinics/{u}/patients",
                             headers={"Accept": "application/json",
                                      "Authorization": f"Bearer {token}"},
                             timeout=EPS_TIMEOUT, allow_redirects=False)
            rows = r.json() if r.status_code == 200 else None
        except (requests.RequestException, ValueError):
            rows = None
        if not isinstance(rows, list):
            complete = False
            continue
        for p in rows:
            if not isinstance(p, dict):
                continue
            g = str(p.get("guid") or "").strip().lower()
            name = " ".join(x for x in (str(p.get("given_name") or "").strip(),
                                        str(p.get("family_name") or "").strip()) if x)
            if g and name:
                out.setdefault(g, name)
    return out, complete and len(units) <= MAX_ROSTER_UNITS


# ---------------------------------------------------------------- the list

@dataclass
class Worklist:
    tab: str
    rows: list = field(default_factory=list)
    hidden: dict = field(default_factory=dict)       # message -> count
    unrouted: int = 0
    sync: Optional[SyncNote] = None
    names_complete: bool = True
    read_only: bool = False
    note: str = ""


def _candidates(blob, tab: str):
    q = JournalTask.query.filter(JournalTask.status == "requested")
    if is_su(blob):
        return q
    if tab == "mina":
        me = _me(blob)
        return q.filter(JournalTask.owner_user_guid == me) if me else None
    on_my_units = unit_list_condition(blob)
    return q.filter(on_my_units) if on_my_units is not None else None


def _reader_unit(blob, task) -> Optional[tuple[str, Optional[str]]]:
    affs = _care_affs(blob)
    for a in affs:
        if a["care_unit_guid"] == task.unit_guid:
            return a["care_unit_guid"], a.get("care_organisation_guid")
    return (affs[0]["care_unit_guid"], affs[0].get("care_organisation_guid")) if affs else None


def _spar_ok(blob, task, cache: dict) -> tuple[bool, str]:
    if is_su(blob):
        return True, ""
    reader = _reader_unit(blob, task)
    if reader is None:
        return False, "Du är inte läkare eller sjuksköterska vid någon vårdenhet."
    author = task.unit_guid or reader[0]
    key = (task.patient_guid, reader[0], author)
    if key not in cache:
        try:
            acc = care_access.check(task.patient_guid, reader_unit=reader[0],
                                    reader_org=reader[1], author_unit=author, author_org=None)
            cache[key] = (acc.allowed, "" if acc.allowed else acc.message)
        except care_access.PatientNotFound:
            cache[key] = (False, "Patienten finns inte i patientregistret (eps).")
        except care_access.Undetermined:
            cache[key] = (False, care_access.MSG_UNDETERMINED)
    return cache[key]


def _judge(rows) -> None:
    """Ask dashboard for verdicts not yet judged (bounded), with the viewer's
    bearer. Updating a `requested` task's limit fields is what the DB guard
    allows; a task closed meanwhile is simply not updated."""
    token = bearer()
    asked = 0
    for t in rows:
        if t.limit_state == "judged" or asked >= MAX_VERDICTS:
            continue
        asked += 1
        o = limits.ask(t.focus_id, t.focus_version, token)
        db.session.execute(update(JournalTask)
                           .where(JournalTask.guid == t.guid, JournalTask.status == "requested")
                           .values(limit_state=o.limit_state, priority=o.priority,
                                   limit_basis=o.basis, limit_checked_at=_now(),
                                   last_modified=_now()))
    if asked:
        db.session.commit()
        db.session.expire_all()


def worklist(blob, tab: str, do_sync: bool = True) -> Worklist:
    tab = tab if tab in ("mina", "enhet") else "mina"
    wl = Worklist(tab=tab, read_only=is_su(blob))
    if do_sync:
        wl.sync = sync_now()
    q = _candidates(blob, tab)
    if q is None:
        wl.note = ("Enhetens lista visas för läkare vid enheten (D6); sjuksköterskor ser "
                   "enhetens Clinical Notes." if tab == "enhet" else "")
        return wl
    if tab == "enhet" and not wl.read_only and not _doctor_units(blob):
        wl.note = ("Som sjuksköterska ser du enhetens Clinical Notes. Enhetens övriga svar "
                   "visas för läkare vid enheten (D6).")
    tasks = q.order_by(JournalTask.authored_on.asc()).limit(MAX_ROWS).all()
    cache: dict = {}
    visible = []
    for t in tasks:
        if not t.owner_user_guid and not t.unit_guid:
            wl.unrouted += 1
            continue
        ok, why = _spar_ok(blob, t, cache)
        if ok:
            visible.append(t)
        else:
            wl.hidden[why] = wl.hidden.get(why, 0) + 1
    _judge(visible)
    visible = [db.session.get(JournalTask, t.guid) for t in visible]
    visible = [t for t in visible if t is not None and t.status == "requested"]
    visible.sort(key=lambda t: (0 if t.attention else 1, t.authored_on))
    my_units = {a["care_unit_guid"]: a["care_unit_name"] for a in affiliations(blob)}
    names, wl.names_complete = _names(sorted({t.unit_guid for t in visible
                                              if t.unit_guid in my_units}))
    for t in visible:
        wl.rows.append(_row(t, names, my_units, blob))
    return wl


def _value_text(snap: dict) -> str:
    if snap.get("value") is not None:
        v = snap["value"]
        v = f"{v:g}".replace(".", ",") if isinstance(v, float) else str(v)
        return f"{v} {snap.get('unit') or ''}".strip()
    return snap.get("text") or "–"


def _row(t: JournalTask, names: dict, my_units: dict, blob) -> dict:
    snap = t.snapshot or {}
    me = _me(blob)
    return {
        "task": t, "guid": t.guid, "patient_guid": t.patient_guid,
        "patient_name": names.get(t.patient_guid.lower()) or "namn okänt",
        "term": snap.get("term") or "okänd term", "value": _value_text(snap),
        "note": snap.get("note"),                            # T-0014
        "effective": sv_time(snap.get("effective")), "authored": sv_time(t.authored_on),
        "version": t.focus_version, "corrected": t.focus_version > 1,
        "observation_status": t.observation_status,
        "limit": limits.describe(t),
        "owner": (("du" if t.owner_user_guid == me else
                   (t.owner_display or "beställaren")) if t.owner_user_guid else
                  f"enhetens lista ({my_units.get(t.unit_guid) or 'okänd enhet'})"),
        "unit_name": my_units.get(t.unit_guid) or "",
        "may_vidimera": may_vidimera_by_role(blob, t),
    }


# ---------------------------------------------------------------- the act

MSG_D5 = ("Vidimering görs av beställaren eller av en läkare vid patientens vårdenhet "
          "(D5). En Clinical Note får också vidimeras av en sjuksköterska där.")


def may_vidimera_by_role(blob, task) -> bool:
    """D5, pure: the orderer, or a doctor affiliated to the task's unit; for a
    Clinical Note (T-0014) also a nurse affiliated to it."""
    if is_su(blob):
        return False
    me = _me(blob)
    if me and task.owner_user_guid and task.owner_user_guid == me:
        return True
    units = ({a["care_unit_guid"] for a in _care_affs(blob)} if is_note_task(task)
             else _doctor_units(blob))
    return bool(task.unit_guid) and task.unit_guid in units


def vidimera(patient: str, actor: Actor, blob: dict, task_guid: str) -> JournalEvent:
    if actor.su or not actor.writes:
        raise JournalError(403, "role", "Endast läkare och sjuksköterskor vid patientens "
                           "vårdenhet vidimerar; en administratör (SU) kan inte vidimera (D5).")
    sf = second_factor.check(blob)
    if not sf.ok:
        raise JournalError(403, "second_factor", sf.message)
    # a correction that arrived since the list was drawn supersedes this task
    note = sync_now()
    if note.state in ("failed", "not_configured"):
        raise JournalError(503, "sync", "Det gick inte att kontrollera mot cdr1 att svaret "
                           "är den senaste versionen. Försök igen om en stund.")
    task = db.session.get(JournalTask, task_guid)
    if task is None or task.patient_guid != patient:
        raise JournalError(404, "no_task", "Uppgiften finns inte för den här patienten.")
    if task.status == "completed":
        raise JournalError(409, "already", f"Svaret är redan vidimerat av "
                           f"{task.completed_by_display or 'någon annan'}.")
    if task.status == "cancelled":
        raise JournalError(409, "cancelled", "Uppgiften är avslutad: "
                           f"{CANCEL_REASON_SV.get(task.status_reason, task.status_reason)}. "
                           "Vidimera den nya versionen i stället.")
    if not may_vidimera_by_role(blob, task):
        raise JournalError(403, "d5", MSG_D5)
    author = task.unit_guid or actor.unit_guid
    try:
        acc = care_access.check(patient, reader_unit=actor.unit_guid,
                                reader_org=actor.care_org, author_unit=author, author_org=None)
    except care_access.PatientNotFound:
        raise JournalError(404, "patient_not_found",
                           "Patienten finns inte i patientregistret (eps).")
    except care_access.Undetermined:
        raise JournalError(503, "care_access_undetermined", care_access.MSG_UNDETERMINED)
    if not acc.allowed:
        raise JournalError(403, "care_access", acc.message)
    now = _now()
    ev = JournalEvent(
        activity="vidimerad", target_type="Observation", target_id=task.focus_id,
        target_version=task.focus_version, target_ref=task.focus_ref, patient_guid=patient,
        encounter_guid=None, agent_user_guid=actor.user_guid,
        agent_display=actor.display or None, agent_role=actor.role,
        agent_hsa_id=actor.hsa_id, agent_legitimation=actor.legitimation,
        unit_guid=actor.unit_guid or None, unit_name=actor.unit_name,
        care_organisation_guid=actor.care_org, reason=None,
        second_factor_method=sf.method, second_factor_verified_at=sf.verified_at,
        session_id=actor.session_id, based_on_task_guid=task.guid,
        recorded_at=now)                          # server time, never the client's
    try:
        db.session.add(ev)
        db.session.flush()
        res = db.session.execute(
            update(JournalTask)
            .where(JournalTask.guid == task.guid, JournalTask.status == "requested")
            .values(status="completed", completed_at=now,
                    completed_by_user_guid=actor.user_guid,
                    completed_by_display=actor.display or None,
                    vidimering_event_guid=ev.guid, last_modified=now))
        if res.rowcount != 1:
            raise IntegrityError("task no longer open", None, None)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise JournalError(409, "event_conflict", "Svaret vidimerades just av någon annan, "
                           "eller har ersatts. Ladda om listan.")
    db.session.expire_all()
    return ev


# ---------------------------------------------------------------- per patient

def for_patient(patient: str, actor: Actor) -> dict:
    """Tasks (all statuses) of one patient for the patient page and the Task
    API, behind the same spärr check as the journal (author = task unit)."""
    from app.journal.service import _access
    tasks = (JournalTask.query.filter(JournalTask.patient_guid == patient)
             .order_by(JournalTask.authored_on.desc()).all())
    out = {"tasks": [], "hidden": {}}
    decisions: dict = {}
    for t in tasks:
        unit = t.unit_guid or actor.unit_guid
        if unit not in decisions:
            decisions[unit] = _access(patient, actor, unit, None)
        acc = decisions[unit]
        if not acc.allowed:
            out["hidden"][acc.message] = out["hidden"].get(acc.message, 0) + 1
            continue
        ev = db.session.get(JournalEvent, t.vidimering_event_guid) \
            if t.vidimering_event_guid else None
        out["tasks"].append({"task": t, "value": _value_text(t.snapshot or {}),
                             "term": (t.snapshot or {}).get("term") or "okänd term",
                             "note": (t.snapshot or {}).get("note"),
                             "limit": limits.describe(t), "event": ev,
                             "authored": sv_time(t.authored_on),
                             "completed": sv_time(t.completed_at),
                             "reason": CANCEL_REASON_SV.get(t.status_reason or "", "")})
    return out
