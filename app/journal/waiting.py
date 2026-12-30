"""What is waiting on the doctor, per patient, for the start page (#1067).

Operator decision 2026-12-02: the start page is the doctor's patient list,
alphabetical, and a patient who is waiting on something gets a light yellow
row and a short text saying what. The list of sources is to be confirmed by
the operator at review; these are the three the code supports today, all read
from dashboard's OWN journal tables (the journal moved here, #1064):

  signeringsbehov     journal_provenance. A post (Encounter or
                      ClinicalImpression: note, care-plan note, medical
                      decision) whose CURRENT version was created
                      (`skapad`/`rattad`) by ME, at a unit I am affiliated to
                      NOW, has no `signerad` event on that version, and is not
                      voided. Two queries, whatever the number of patients.
  att vidimera        journal_task, status `requested`, exactly the worklist's
                      two tabs together (app/vidimering/service._candidates):
                      owner = me (I ordered it), or the task's unit is one
                      where I am affiliated as LÄKARE (D6), or as SJUKSKÖTERSKA
                      when the task is a Clinical Note (T-0014). One query.
  olästa meddelanden  journal_recipient + inbox_event, exactly the inbox
                      (app/journal/inbox._candidates/_status): addressed to one
                      of my (unit, care role) addresses, not my own post, and
                      neither read nor acknowledged by me. Two queries.

SPÄRR. A marker must not reveal anything behind a spärr the doctor cannot
see. The worklist and the inbox show a row only after eps care-access-check
passes for it; the markers keep that property by asking the SAME check
(app/journal/care_access.check, the person's own bearer) for every pending
task and unread post before counting it. A refused check is not counted and
not mentioned (a "?" there would itself say that something exists). The
signing marker needs no check: it counts only versions I wrote myself, at a
unit I am affiliated to now, and eps's zone rule never applies a spärr inward
("Zone 1 — the authoring unit's own data", care_access_policy.py).

UNKNOWN IS NEVER "NOTHING" (CLAUDE.md: an empty summary is not a pass).
  * a table that cannot be read, or the journal being DORMANT (it still lives
    in record.pdhc until the cutover), makes that source UNKNOWN for the whole
    page: a banner names it and every row without a confirmed marker for it
    carries a "?";
  * eps not answering a check, or the check budget running out, makes the
    source PARTIAL: the same banner and "?", for the same reason. The "?" goes
    on every unmarked row, not only on the rows whose check failed, so that
    it says nothing about which patient has something pending;
  * a candidate list that hit its row cap is PARTIAL too (older items may be
    missing).

FAN-OUT. Only pending items for patients ON THE LIST are checked, one eps call
per distinct (patient, reader unit, author unit), at most MAX_SPARR_CHECKS per
page load; after the first check eps cannot answer, no more are asked (a down
eps would otherwise cost 8 s per row). With nothing pending the page makes no
eps check at all.

The vidimering tasks are as the last sync made them (the sync runs when the
worklist is opened, `flask sync-vidimering` otherwise): this page does not
read cdr1's change feed, which costs one vread per new result.

No names, no personnummer, no journal text here: counts and states only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

from sqlalchemy import func, or_

from app.journal import care_access, inbox
from app.journal.access import affiliations, is_su, journal_active
from app.journal.models import JournalEvent, JournalTask, db

SIGN, VIDIM, INBOX = "sign", "vidim", "inbox"
SOURCES = (SIGN, VIDIM, INBOX)
LABEL_SV = {SIGN: "signeringsbehov", VIDIM: "att vidimera", INBOX: "olästa meddelanden"}
SOURCE_SV = {SIGN: "signeringsbehov (journalen)",
             VIDIM: "svar att vidimera",
             INBOX: "olästa meddelanden i inkorgen"}

#: eps care-access-checks one page load may make
MAX_SPARR_CHECKS = 40
#: candidate rows one source reads (newest first); more -> PARTIAL
MAX_TASKS = 500

POST_TYPES = ("Encounter", "ClinicalImpression")
VERSIONING = ("skapad", "rattad", "makulerad", "felregistrerad")
VOIDING = ("makulerad", "felregistrerad")

OK, PARTIAL, UNKNOWN = "ok", "partial", "unknown"


@dataclass
class Waiting:
    #: patient guid (lower-case) -> {source: count}; only counts > 0
    counts: dict = field(default_factory=dict)
    #: source -> ok | partial | unknown
    state: dict = field(default_factory=dict)
    #: source -> why it is partial/unknown (Swedish, for the banner)
    why: dict = field(default_factory=dict)
    sparr_checks: int = 0
    applies: bool = True       # False for an SU: the start page marks nothing

    def uncertain(self) -> list[str]:
        return [s for s in SOURCES if self.state.get(s) in (PARTIAL, UNKNOWN)]

    def row(self, guid: str) -> dict:
        """The marker for one row: {"marks": [(source, count, text)],
        "unknown": [source labels], "waiting": bool}."""
        c = self.counts.get(str(guid).lower(), {})
        marks = [(s, c[s], f"{c[s]} {LABEL_SV[s]}" if c[s] > 1 else LABEL_SV[s])
                 for s in SOURCES if c.get(s)]
        unknown = [LABEL_SV[s] for s in self.uncertain() if not c.get(s)]
        return {"marks": marks, "unknown": unknown, "waiting": bool(marks)}

    def snapshot(self) -> dict:
        """For the audit row: states and totals, never a patient."""
        return {"state": dict(self.state), "sparr_checks": self.sparr_checks,
                "patients_waiting": len(self.counts)}


def _add(w: Waiting, patient: str, source: str, n: int = 1) -> None:
    w.counts.setdefault(patient.lower(), {}).setdefault(source, 0)
    w.counts[patient.lower()][source] += n


def _mark(w: Waiting, source: str, state: str, why: str) -> None:
    order = {OK: 0, PARTIAL: 1, UNKNOWN: 2}
    if order[state] > order[w.state.get(source, OK)]:
        w.state[source] = state
        w.why[source] = why


class _SparrGate:
    """eps care-access-check, deduplicated, budgeted, stopping at the first
    failure. allowed() -> True | False | None (None = not known)."""

    def __init__(self, budget: int):
        self.budget = budget
        self.asked = 0
        self.down = False
        self.cache: dict = {}

    def allowed(self, patient: str, reader_unit: str, reader_org: Optional[str],
                author_unit: str) -> Optional[bool]:
        key = (patient.lower(), reader_unit, author_unit)
        if key in self.cache:
            return self.cache[key]
        if self.down or self.asked >= self.budget:
            return None
        self.asked += 1
        try:
            val: Optional[bool] = care_access.check(
                patient, reader_unit=reader_unit, reader_org=reader_org,
                author_unit=author_unit, author_org=None).allowed
        except care_access.PatientNotFound:
            val = False
        except care_access.Undetermined:
            val = None
            self.down = True
        self.cache[key] = val
        return val

    def why(self) -> str:
        if self.down:
            return "spärrkontrollen i patientregistret (eps) svarade inte"
        return (f"fler än {self.budget} spärrkontroller skulle behövas; "
                "öppna listan för källan")


# ---------------------------------------------------------------- the sources

def _signing(w: Waiting, me: str, units: set, patients: set) -> None:
    mine = (db.session.query(JournalEvent.target_type, JournalEvent.target_id)
            .filter(func.lower(JournalEvent.agent_user_guid) == me,
                    JournalEvent.activity.in_(("skapad", "rattad")),
                    JournalEvent.target_type.in_(POST_TYPES),
                    func.lower(JournalEvent.unit_guid).in_(sorted(units)),
                    func.lower(JournalEvent.patient_guid).in_(sorted(patients)))
            .distinct().all())
    ids = sorted({tid for _, tid in mine})
    if not ids:
        return
    events = (JournalEvent.query.filter(JournalEvent.target_id.in_(ids),
                                        JournalEvent.target_type.in_(POST_TYPES)).all())
    posts: dict = {}
    for e in events:
        posts.setdefault((e.target_type, e.target_id), []).append(e)
    for evs in posts.values():
        if any(e.activity in VOIDING for e in evs):
            continue
        made = [e for e in evs if e.activity in VERSIONING]
        if not made:
            continue
        cur = max(int(e.target_version) for e in made)
        creator = [e for e in made if int(e.target_version) == cur
                   and e.activity in ("skapad", "rattad")]
        if not creator:
            continue
        c = creator[0]
        if str(c.agent_user_guid or "").lower() != me:
            continue
        if str(c.unit_guid or "").lower() not in units:
            continue
        if str(c.patient_guid or "").lower() not in patients:
            continue
        if any(e.activity == "signerad" and int(e.target_version) == cur for e in evs):
            continue
        _add(w, c.patient_guid, SIGN)


def _care_affs(blob) -> list[dict]:
    return [a for a in affiliations(blob) if a["role"] in ("doctor", "nurse")]


def _vidim(w: Waiting, blob, me: str, patients: set, gate: _SparrGate) -> None:
    from app.vidimering.service import unit_list_condition
    conds = []
    if me:
        conds.append(func.lower(JournalTask.owner_user_guid) == me)
    on_my_units = unit_list_condition(blob)
    if on_my_units is not None:
        conds.append(on_my_units)
    if not conds:
        return
    tasks = (JournalTask.query
             .filter(JournalTask.status == "requested", or_(*conds),
                     func.lower(JournalTask.patient_guid).in_(sorted(patients)))
             .order_by(JournalTask.authored_on.desc()).limit(MAX_TASKS).all())
    if len(tasks) >= MAX_TASKS:
        _mark(w, VIDIM, PARTIAL, f"fler än {MAX_TASKS} öppna uppgifter")
    affs = _care_affs(blob)
    for t in tasks:
        unit = str(t.unit_guid or "").lower()
        # the reader is my affiliation at the task's unit, else my first care
        # affiliation — exactly app/vidimering/service._reader_unit
        reader = next((a for a in affs if a["care_unit_guid"] == unit), affs[0] if affs else None)
        if reader is None:
            continue          # the worklist hides it too: not läkare/ssk anywhere
        ok = gate.allowed(t.patient_guid, reader["care_unit_guid"],
                          reader.get("care_organisation_guid"), unit or reader["care_unit_guid"])
        if ok is None:
            _mark(w, VIDIM, PARTIAL, gate.why())
        elif ok:
            _add(w, t.patient_guid, VIDIM)


def _inbox(w: Waiting, blob, me: str, patients: set, gate: _SparrGate) -> None:
    cands = inbox._candidates(blob)
    if len(cands) >= inbox.MAX_ROWS:
        _mark(w, INBOX, PARTIAL, f"fler än {inbox.MAX_ROWS} adresserade poster")
    cands = [(r, a) for r, a in cands if str(r.patient_guid).lower() in patients]
    status = inbox._status(me_raw(blob), [r.post_ref for r, _ in cands])
    for r, aff in cands:
        if status.get(r.post_ref):
            continue                       # read or acknowledged
        ok = gate.allowed(r.patient_guid, aff["care_unit_guid"],
                          aff.get("care_organisation_guid"), r.care_unit_guid)
        if ok is None:
            _mark(w, INBOX, PARTIAL, gate.why())
        elif ok:
            _add(w, r.patient_guid, INBOX)


def me_raw(blob) -> str:
    return str((blob or {}).get("user_guid") or "")


def _run(w: Waiting, source: str, fn, *args) -> None:
    try:
        fn(w, *args)
    except Exception:  # noqa: BLE001 - a source that cannot be read is UNKNOWN
        db.session.rollback()
        for counts in w.counts.values():
            counts.pop(source, None)
        w.counts = {k: v for k, v in w.counts.items() if v}
        _mark(w, source, UNKNOWN, "källan kunde inte läsas")


def for_patients(blob, patient_guids: Iterable[str]) -> Waiting:
    """The markers for these patients (the guids on the caller's list)."""
    w = Waiting()
    if is_su(blob):
        w.applies = False
        return w
    patients = {str(g).lower() for g in patient_guids if g}
    for s in SOURCES:
        w.state[s] = OK
    if not journal_active():
        for s in SOURCES:
            _mark(w, s, UNKNOWN, "journalen är inte i drift här ännu (den finns kvar i "
                  "record.pdhc)")
        return w
    if not patients:
        return w
    me = me_raw(blob).lower()
    units = {a["care_unit_guid"] for a in affiliations(blob)}
    gate = _SparrGate(MAX_SPARR_CHECKS)
    _run(w, SIGN, _signing, me, units, patients)
    _run(w, VIDIM, _vidim, blob, me, patients, gate)
    _run(w, INBOX, _inbox, blob, me, patients, gate)
    w.sparr_checks = gate.asked
    return w
