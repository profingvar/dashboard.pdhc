"""The journal's tables in dashboard.pdhc (#1064, moved from record.pdhc).

MOVED, NOT CHANGED (plan principle 1): the same table names, the same column
names and types, the same GUIDs, the same CHECK constraints and the same
triggers as record.pdhc's rec0002jprov/rec0003vidim/rec0004beslut, so the
rows exported from record import here byte for byte (app/journal/transfer.py,
step 4) and an extract made before the move names the same events.

  journal_provenance  one row per journal EVENT (model JournalEvent):
                      skapad, signerad, kontrasignerad, rattad, makulerad,
                      felregistrerad, vidimerad — on ONE version of a post in
                      cdr1. APPEND-ONLY (app/journal/append_only.py).
  journal_task        one vidimering task per Observation version; the status
                      moves once, guarded by the DB (app/journal/task_guard.py)
  vidimering_cursor   how far the sync has read cdr1's change feed
  journal_cutover     NEW in dashboard: one row, written LAST by
                      `flask journal-import --apply` (#1064 step 5). Until it
                      exists the journal is DORMANT: pages and API 503, the
                      sync refuses. Append-only.

The canonical FHIR URLs stay https://record.pdhc.se/fhir/... (B3): they are
names, not addresses, and every decision in cdr1 carries one.

B7 (MDR): this package is DOCUMENTATION. It is not part of dashboard's
class IIa limit function; the only call into that function is
app/vidimering/limits.ask -> app/dashboard/limit_verdict.observation_limit.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from app.journal import append_only
from app.models import JSONB, DashboardAudit, db


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


#: JournalAktivitet (ig/input/fsh/terminologi.fsh). `vidimerad` is stage 4's.
ACTIVITIES = ("skapad", "rattad", "signerad", "kontrasignerad", "vidimerad",
              "makulerad", "felregistrerad")
ACTIVITY_SV = {"skapad": "Skapad", "rattad": "Rättad (ny version)", "signerad": "Signerad",
               "kontrasignerad": "Kontrasignerad", "vidimerad": "Vidimerad",
               "makulerad": "Makulerad", "felregistrerad": "Felregistrerad"}
#: The activities that must carry a reason (row CHECK, form, service).
REASON_REQUIRED = ("rattad", "makulerad", "felregistrerad")
#: Every activity except `skapad` needs a login with a second factor (D4);
#: the row must name the method (row CHECK).
SECOND_FACTOR_REQUIRED = ("rattad", "signerad", "kontrasignerad", "vidimerad",
                          "makulerad", "felregistrerad")
ROLE_SV = {"doctor": "läkare", "nurse": "sjuksköterska", "su_admin": "systemadministratör"}
#: provenance-participant-type per activity: who signs is the author of that
#: version's attestation; a countersignature is an attester (the IG example
#: SigneringBestallning uses author for `signerad`).
AGENT_TYPE = {"kontrasignerad": "attester", "vidimerad": "verifier"}

CS_ACTIVITY = "https://record.pdhc.se/fhir/CodeSystem/journal-aktivitet"
PROFILE_SIGNERING = "https://record.pdhc.se/fhir/StructureDefinition/journal-signering"
HSA_SYSTEM = "urn:oid:1.2.752.129.2.1.4.1"
REASON_EXT = "http://hl7.org/fhir/4.0/StructureDefinition/extension-Provenance.reason"


def _sql_in(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


#: ck_jprov_su_actions as deployed by rec0002jprov (an SU only corrects and
#: voids), and as rec0004beslut replaces it (#1057: also creates and signs a
#: medical decision — post_kind 'beslut').
SU_ACTIONS_V1 = ("agent_role <> 'su_admin' OR activity IN ('rattad', 'makulerad', "
                 "'felregistrerad')")
#: COALESCE, not `post_kind = 'beslut'`: for a row with post_kind NULL that
#: comparison is NULL, the whole OR is NULL, and a CHECK PASSES on NULL — an
#: SU signing a plain note would have been let through (caught by
#: test_the_database_refuses_a_malformed_event[su signs]).
SU_ACTIONS_V2 = (SU_ACTIONS_V1 + " OR (COALESCE(post_kind, '') = 'beslut' AND activity IN "
                 "('skapad', 'signerad'))")

#: DB-level rules, shared by the model (create_all) and the migration so they
#: cannot drift. The database refuses a row that breaks them even if the code
#: is wrong — the same principle as the append-only trigger.
PROVENANCE_CHECKS = (
    ("ck_jprov_activity", f"activity IN {_sql_in(ACTIVITIES)}"),
    ("ck_jprov_target_versioned",
     "target_version >= 1 AND target_ref = target_type || '/' || target_id "
     "|| '/_history/' || CAST(target_version AS VARCHAR)"),
    ("ck_jprov_reason",
     f"activity NOT IN {_sql_in(REASON_REQUIRED)} OR "
     "(reason IS NOT NULL AND length(trim(reason)) > 0)"),
    ("ck_jprov_second_factor",
     f"activity NOT IN {_sql_in(SECOND_FACTOR_REQUIRED)} OR "
     "(second_factor_method IS NOT NULL AND length(second_factor_method) > 0)"),
    ("ck_jprov_role", "agent_role IN ('doctor', 'nurse', 'su_admin')"),
    # an SU acts only on the author-or-SU activities (operator, 2026-11-25),
    # and — on a MEDICAL DECISION only — creates and signs (operator,
    # 2026-11-25, #1057). Never countersigns, never vidimerar.
    ("ck_jprov_su_actions", SU_ACTIONS_V2),
    # a care professional acts from a unit; an SU has none
    ("ck_jprov_unit", "unit_guid IS NOT NULL OR agent_role = 'su_admin'"),
    # #1056: a vidimering is of an incoming RESULT (an Observation version in
    # cdr1) and always completes a task (JournalVidimering): Provenance.basedOn
    ("ck_jprov_vidimerad",
     "activity <> 'vidimerad' OR (target_type = 'Observation' "
     "AND based_on_task_guid IS NOT NULL)"),
    # #1057: a medical decision is a ClinicalImpression; every event on one
    # carries post_kind 'beslut' (rec0004). #1065 (jrnl1065a): also
    # 'vardplan', a care-plan note — also a ClinicalImpression.
    ("ck_jprov_kind", None),
    # #1057, operator decision 2026-11-25 (RATIFIED): a medical decision is
    # made — created, signed, corrected, voided — by a LÄKARE at the
    # patient's unit or an SU. Never a sjuksköterska. #1065: the rule is about
    # DECISIONS, so it now names 'beslut' (a care-plan note is written by a
    # läkare or a sjuksköterska like any note).
    ("ck_jprov_beslut_role", None),
)

#: #1057's forms of the two kind rules — what jrnl1064a created (record's
#: rec0004beslut), kept so that revision builds exactly what was deployed.
KIND_V1 = "post_kind IS NULL OR (post_kind = 'beslut' AND target_type = 'ClinicalImpression')"
BESLUT_ROLE_V1 = "post_kind IS NULL OR agent_role IN ('doctor', 'su_admin')"
#: #1065 (jrnl1065a). Post kinds: 'beslut' (#1057), 'vardplan' (#1065).
POST_KINDS = ("beslut", "vardplan")
KIND_V2 = (f"post_kind IS NULL OR (post_kind IN {_sql_in(POST_KINDS)} "
           "AND target_type = 'ClinicalImpression')")
#: COALESCE for the same reason as SU_ACTIONS_V2: `post_kind <> 'beslut'` is
#: NULL for a plain note, and the OR must not depend on a NULL.
BESLUT_ROLE_V2 = "COALESCE(post_kind, '') <> 'beslut' OR agent_role IN ('doctor', 'su_admin')"

_FINAL = {"ck_jprov_kind": KIND_V2, "ck_jprov_beslut_role": BESLUT_ROLE_V2}
_V1 = {"ck_jprov_kind": KIND_V1, "ck_jprov_beslut_role": BESLUT_ROLE_V1}
#: the CHECKs jrnl1064a created (#1064, deployed 2026-11-27)
PROVENANCE_CHECKS_1064A = tuple((n, sql if sql is not None else _V1[n])
                                for n, sql in PROVENANCE_CHECKS)
#: the CHECKs as they stand after jrnl1065a (create_all, the model)
PROVENANCE_CHECKS = tuple((n, sql if sql is not None else _FINAL[n])
                          for n, sql in PROVENANCE_CHECKS)

#: Constraints added after rec0002jprov, created by later revisions; rec0002
#: filters them out so its DDL stays what was deployed on 2026-11-25.
LATER_PROVENANCE_CHECKS = {"ck_jprov_vidimerad": "rec0003vidim",
                           "ck_jprov_kind": "rec0004beslut",
                           "ck_jprov_beslut_role": "rec0004beslut"}


class JournalEvent(db.Model):
    """One journal event on ONE version of a post (FHIR Provenance,
    profile JournalSignering). Append-only: a signature, a correction or a
    voiding is a NEW row, never an edit of an old one.

    `recorded_at` is set by the server (plan §2.4); nothing in the request can
    set it. The post's text is NOT here (D1, plan §9): only the reference.

    `second_factor_method` / `second_factor_verified_at`: the JournalSignering
    profile has no element for "how the person authenticated", so the method
    is kept in the row, shown in the UI and the extract, and written into the
    Provenance's narrative — not invented as an extension the IG does not
    define.
    """
    __tablename__ = "journal_provenance"
    __table_args__ = tuple(db.CheckConstraint(sql, name=name) for name, sql in PROVENANCE_CHECKS) + (
        db.UniqueConstraint("target_ref", "activity", "agent_user_guid",
                            name="uq_jprov_once_per_person"),
    )
    guid = db.Column(db.String(36), primary_key=True, default=_uuid)
    recorded_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False, index=True)
    activity = db.Column(db.String(32), nullable=False)
    target_type = db.Column(db.String(40), nullable=False)
    target_id = db.Column(db.String(36), nullable=False, index=True)
    target_version = db.Column(db.Integer, nullable=False)
    target_ref = db.Column(db.String(160), nullable=False)
    patient_guid = db.Column(db.String(36), nullable=False, index=True)
    #: the vårdkontakt: for an Encounter post its own id, for a note its encounter
    encounter_guid = db.Column(db.String(36), nullable=True, index=True)
    agent_user_guid = db.Column(db.String(128), nullable=False)
    agent_display = db.Column(db.String(256), nullable=True)
    agent_role = db.Column(db.String(16), nullable=False)          # doctor | nurse | su_admin
    agent_hsa_id = db.Column(db.String(31), nullable=True)
    agent_legitimation = db.Column(db.String(40), nullable=True)
    unit_guid = db.Column(db.String(36), nullable=True)   # NULL only for an SU
    unit_name = db.Column(db.String(256), nullable=True)
    care_organisation_guid = db.Column(db.String(36), nullable=True)
    reason = db.Column(db.Text, nullable=True)
    second_factor_method = db.Column(db.String(32), nullable=True)
    second_factor_verified_at = db.Column(db.String(64), nullable=True)
    session_id = db.Column(db.String(128), nullable=True)
    #: #1056: the JournalVidimering task a vidimering completes (rec0003).
    based_on_task_guid = db.Column(db.String(36), nullable=True, index=True)
    #: #1057: 'beslut' on EVERY event of a medical decision (a ClinicalImpression
    #: that is not a plain journal note); NULL otherwise (rec0004). Known
    #: before cdr1 is read, so the D5/operator role rule for decisions is
    #: applied — and enforced by ck_jprov_beslut_role — without trusting a URL.
    post_kind = db.Column(db.String(16), nullable=True)

    def to_fhir(self, base_url: str = "https://record.pdhc.se") -> dict:
        """FHIR R5 Provenance valid against JournalSignering: version-specific
        target (invariant signering-1), server `recorded`, activity from
        JournalAktivitetVS, patient, agent with type. `signature` is left out
        in the pilot (D4)."""
        at = self.recorded_at
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        when = at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if at else None
        if self.agent_hsa_id:
            who_ident = {"system": HSA_SYSTEM, "value": self.agent_hsa_id}
        else:
            who_ident = {"system": "urn:ietf:rfc:3986", "value": f"urn:uuid:{self.agent_user_guid}"}
        agent = {
            "type": {"coding": [{
                "system": "http://terminology.hl7.org/CodeSystem/provenance-participant-type",
                "code": AGENT_TYPE.get(self.activity, "author")}]},
            "role": [{"text": ROLE_SV.get(self.agent_role, self.agent_role)}],
            "who": {"type": "PractitionerRole", "identifier": who_ident,
                    "display": self.agent_display or self.agent_user_guid},
        }
        if self.unit_guid:
            agent["onBehalfOf"] = {"type": "Organization",
                                   "identifier": {"system": "urn:ietf:rfc:3986",
                                                  "value": f"urn:uuid:{self.unit_guid}"},
                                   **({"display": self.unit_name} if self.unit_name else {})}
        out = {
            "resourceType": "Provenance",
            "id": self.guid,
            "meta": {"profile": [PROFILE_SIGNERING]},
            "target": [{"reference": self.target_ref}],
            "occurredDateTime": when,
            "recorded": when,
            "activity": {"coding": [{"system": CS_ACTIVITY, "code": self.activity,
                                     "display": ACTIVITY_SV.get(self.activity, self.activity)}]},
            "patient": {"reference": f"Patient/{self.patient_guid}"},
            "agent": [agent],
        }
        if self.encounter_guid:
            out["encounter"] = {"reference": f"Encounter/{self.encounter_guid}"}
        if self.based_on_task_guid:
            out["basedOn"] = [{"reference": f"Task/{self.based_on_task_guid}"}]
        if self.reason:
            # R5 Provenance has no reason element (R4's `reason` was removed;
            # `why` does not exist — the HL7 validator rejects it). The
            # cross-version extension for R4 Provenance.reason carries it as
            # data; the validator resolves it (0 errors, 2026-11-25).
            out["extension"] = [{"url": REASON_EXT, "valueCodeableConcept": {"text": self.reason}}]
        out["text"] = {"status": "generated", "div": self._narrative()}
        return out

    def _narrative(self) -> str:
        """Human-readable, and the only place in the resource for HOW the
        person authenticated (the profile has no element for it)."""
        from html import escape
        parts = [f"{ACTIVITY_SV.get(self.activity, self.activity)}: {self.target_ref}",
                 f"av {self.agent_display or self.agent_user_guid} "
                 f"({ROLE_SV.get(self.agent_role, self.agent_role)}"
                 f"{', HSA-id ' + self.agent_hsa_id if self.agent_hsa_id else ''})"]
        if self.second_factor_method:
            parts.append(f"inloggad med andra faktor ({self.second_factor_method})")
        if self.reason:
            parts.append(f"skäl: {self.reason}")
        return ('<div xmlns="http://www.w3.org/1999/xhtml"><p>'
                + escape(", ".join(parts)) + "</p></div>")


append_only.install([JournalEvent])


# ---------------------------------------------------------------- #1056 vidimering

TASK_STATUSES = ("requested", "completed", "cancelled")
TASK_STATUS_SV = {"requested": "att vidimera", "completed": "vidimerad",
                  "cancelled": "avbruten"}
#: why a task was cancelled without a vidimering
CANCEL_REASON_SV = {"superseded": "ersatt av en nyare version av svaret",
                    "entered_in_error": "svaret är makulerat i källan (entered-in-error)"}
#: the observation statuses that make a task (plan §7 stage 4: slutliga och
#: korrigerade svar)
TASK_OBSERVATION_STATUSES = ("final", "amended", "corrected")
#: limit_state: pending (never asked), judged (dashboard gave a verdict it
#: could stand behind) or unavailable (it could not; shown and SORTED as if
#: abnormal, asked again next time)
LIMIT_STATES = ("pending", "judged", "unavailable")
PROFILE_VIDIMERING = "https://record.pdhc.se/fhir/StructureDefinition/journal-vidimering"
CS_UPPGIFT = "https://record.pdhc.se/fhir/CodeSystem/journal-uppgift"

TASK_CHECKS = (
    ("ck_jtask_status", f"status IN {_sql_in(TASK_STATUSES)}"),
    ("ck_jtask_priority", "priority IN ('routine', 'urgent')"),
    ("ck_jtask_limit_state", f"limit_state IN {_sql_in(LIMIT_STATES)}"),
    ("ck_jtask_obs_status", f"observation_status IN {_sql_in(TASK_OBSERVATION_STATUSES)}"),
    ("ck_jtask_focus_versioned",
     "focus_version >= 1 AND focus_ref = 'Observation/' || focus_id "
     "|| '/_history/' || CAST(focus_version AS VARCHAR)"),
    ("ck_jtask_completed",
     "status <> 'completed' OR (completed_at IS NOT NULL AND completed_by_user_guid IS NOT NULL "
     "AND vidimering_event_guid IS NOT NULL)"),
    ("ck_jtask_cancelled",
     "status <> 'cancelled' OR (status_reason IS NOT NULL AND completed_at IS NULL "
     "AND vidimering_event_guid IS NULL)"),
    ("ck_jtask_open",
     "status <> 'requested' OR (completed_at IS NULL AND vidimering_event_guid IS NULL "
     "AND status_reason IS NULL)"),
)


class JournalTask(db.Model):
    """One vidimering task (FHIR Task, profile JournalVidimering) on ONE
    version of an Observation in cdr1. Made by the sync from cdr1's change
    feed (app/vidimering/sync.py), never by a person.

    NOT append-only — the status moves once — but guarded by the DATABASE
    (app/task_guard.py): no row is ever deleted, the identity columns (focus,
    patient, owner, unit, authored_on, snapshot) never change, and a task that
    is completed or cancelled cannot change AT ALL. The vidimering itself is a
    journal_provenance row (append-only) that this row points to.

    `snapshot` holds what the worklist shows of the result (term, value,
    unit, time), copied from the version it names. cdr1's history is
    append-only (#1054), so a version-specific copy cannot drift from its
    source; it saves the worklist one cdr1 read per row.
    """
    __tablename__ = "journal_task"
    __table_args__ = tuple(db.CheckConstraint(sql, name=name) for name, sql in TASK_CHECKS) + (
        db.UniqueConstraint("focus_ref", name="uq_jtask_one_per_version"),
    )
    guid = db.Column(db.String(36), primary_key=True, default=_uuid)
    authored_on = db.Column(db.DateTime(timezone=True), default=_now, nullable=False, index=True)
    last_modified = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)
    status = db.Column(db.String(16), nullable=False, default="requested", index=True)
    status_reason = db.Column(db.String(32), nullable=True)
    superseded_by_task_guid = db.Column(db.String(36), nullable=True)
    focus_id = db.Column(db.String(64), nullable=False, index=True)
    focus_version = db.Column(db.Integer, nullable=False)
    focus_ref = db.Column(db.String(160), nullable=False)
    observation_status = db.Column(db.String(16), nullable=False)
    patient_guid = db.Column(db.String(36), nullable=False, index=True)
    #: the orderer (beställaren, D6): clinical_context.requester_user_guid
    owner_user_guid = db.Column(db.String(128), nullable=True, index=True)
    owner_display = db.Column(db.String(256), nullable=True)
    #: the PATIENT's care unit at order time: observation.patient_org_guid
    unit_guid = db.Column(db.String(36), nullable=True, index=True)
    service_request_guid = db.Column(db.String(64), nullable=True)
    feed_seq = db.Column(db.BigInteger().with_variant(db.Integer, "sqlite"), nullable=True)
    snapshot = db.Column(JSONB, nullable=False, default=dict)
    priority = db.Column(db.String(8), nullable=False, default="urgent")
    limit_state = db.Column(db.String(16), nullable=False, default="pending")
    #: {status, low, high, unit, sourceKind, carePlanGuid, planDefinitionName,
    #:  comparedValue, value, value_unit, reason, limitKind} — dashboard's wire
    limit_basis = db.Column(JSONB, nullable=True)
    limit_checked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_by_user_guid = db.Column(db.String(128), nullable=True)
    completed_by_display = db.Column(db.String(256), nullable=True)
    vidimering_event_guid = db.Column(db.String(36), nullable=True)

    @property
    def attention(self) -> bool:
        """Sorted FIRST: outside the limit, OR not known to be inside it."""
        return self.priority == "urgent"

    def to_fhir(self, base_url: str = "https://record.pdhc.se") -> dict:
        def z(dt):
            if dt is None:
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        out = {
            "resourceType": "Task", "id": self.guid,
            "meta": {"profile": [PROFILE_VIDIMERING]},
            "status": self.status, "intent": "order", "priority": self.priority,
            "code": {"coding": [{"system": CS_UPPGIFT, "code": "vidimering",
                                 "display": "Vidimering av svar"}]},
            "focus": {"reference": self.focus_ref},
            "for": {"reference": f"Patient/{self.patient_guid}"},
            "authoredOn": z(self.authored_on), "lastModified": z(self.last_modified),
        }
        if self.owner_user_guid:
            out["owner"] = {"type": "Practitioner",
                            "identifier": {"system": "urn:ietf:rfc:3986",
                                           "value": f"urn:uuid:{self.owner_user_guid}"},
                            **({"display": self.owner_display} if self.owner_display else {})}
        elif self.unit_guid:
            out["owner"] = {"type": "Organization",
                            "identifier": {"system": "urn:ietf:rfc:3986",
                                           "value": f"urn:uuid:{self.unit_guid}"}}
        if self.status_reason:
            out["statusReason"] = {"text": CANCEL_REASON_SV.get(self.status_reason,
                                                                self.status_reason)}
        b = self.limit_basis or {}
        word = {"above": "över gränsen", "below": "under gränsen", "inside": "inom gränsen",
                "no_limit": "ingen gräns satt", "not_numeric": "textvärde"}.get(
            b.get("status") or "", "gränskontroll ej tillgänglig")
        term = (self.snapshot or {}).get("term") or "svar"
        out["description"] = f"{term}: {word}"
        return out


class VidimeringCursor(db.Model):
    """How far the sync has read cdr1's change feed (one row per feed)."""
    __tablename__ = "vidimering_cursor"
    feed = db.Column(db.String(32), primary_key=True)
    seq = db.Column(db.BigInteger().with_variant(db.Integer, "sqlite"), nullable=False)
    initialised_as = db.Column(db.String(16), nullable=False)    # from_start | at_head
    updated_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)


class JournalCutover(db.Model):
    """The switch that turns the journal on in dashboard (#1064 step 5).

    Written once, LAST, by `flask journal-import --apply` in the same
    transaction as the imported rows, so the journal opens only when the
    import has committed and its digests matched. Without a row the journal
    is dormant (app/journal/access.journal_active)."""
    __tablename__ = "journal_cutover"
    guid = db.Column(db.String(36), primary_key=True, default=_uuid)
    cut_over_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)
    source_service = db.Column(db.String(64), nullable=False)
    export_generated_at = db.Column(db.String(64), nullable=True)
    counts = db.Column(JSONB, nullable=False, default=dict)
    digests = db.Column(JSONB, nullable=False, default=dict)
    imported_by = db.Column(db.String(128), nullable=True)


# ---------------------------------------------------------------- #1065 inbox

#: The three care roles sso seeds (sso.pdhc/app/src/models/role.py) —
#: @läkare, @sjuksköterska, @övrig vårdpersonal. Since #1065 C3 the address
#: roles are READ from sso's register (app/journal/address_roles.py); these
#: three are its fail-safe list and the Swedish names of the seed roles.
ADDRESS_ROLES = ("doctor", "nurse", "other_care")
ADDRESS_SV = {"doctor": "läkare", "nurse": "sjuksköterska", "other_care": "övrig vårdpersonal"}
INBOX_EVENTS = ("read", "acknowledged")
INBOX_EVENT_SV = {"read": "läst", "acknowledged": "kvitterad"}

#: ck_jrcpt_role as jrnl1065a created it (the three roles, pinned)
RECIPIENT_ROLE_1065A = f"role IN {_sql_in(ADDRESS_ROLES)}"
#: since jrnl1065b (C3): any care-role CODE from sso's register — lower-case,
#: 1-64 characters, no space, never the SU pseudo-role. Portable (Postgres and
#: SQLite); the app checks the exact shape (address_roles.CODE_RE) and that
#: the role is a care role in sso's register before it writes.
RECIPIENT_ROLE_V2 = ("role = lower(role) AND length(role) BETWEEN 1 AND 64 "
                     "AND role NOT LIKE '% %' AND role <> 'su_admin'")
RECIPIENT_CHECKS = (
    ("ck_jrcpt_role", RECIPIENT_ROLE_V2),
    ("ck_jrcpt_post_versioned",
     "post_version >= 1 AND post_ref = post_type || '/' || post_id "
     "|| '/_history/' || CAST(post_version AS VARCHAR)"),
    # C4 (operator 2026-11-30): only the unit the note is written at
    ("ck_jrcpt_own_unit", "care_unit_guid = sender_unit_guid"),
)
#: the CHECKs jrnl1065a created (deployed 2026-11-30)
RECIPIENT_CHECKS_1065A = (("ck_jrcpt_role", RECIPIENT_ROLE_1065A),) + RECIPIENT_CHECKS[1:]
INBOX_EVENT_CHECKS = (
    ("ck_inbox_event", f"event IN {_sql_in(INBOX_EVENTS)}"),
)


class JournalRecipient(db.Model):
    """One functional address of one journal post (#1065): (the post's
    version, the unit it was written at, a care ROLE). A copy is a
    notification, not a task (C2). Append-only: an address is never changed
    or withdrawn; a voided post shows as voided in the inbox."""
    __tablename__ = "journal_recipient"
    __table_args__ = tuple(db.CheckConstraint(sql, name=name)
                           for name, sql in RECIPIENT_CHECKS) + (
        db.UniqueConstraint("post_ref", "care_unit_guid", "role", name="uq_jrcpt_once"),
    )
    guid = db.Column(db.String(36), primary_key=True, default=_uuid)
    created_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False, index=True)
    patient_guid = db.Column(db.String(36), nullable=False, index=True)
    post_type = db.Column(db.String(40), nullable=False)
    post_id = db.Column(db.String(36), nullable=False, index=True)
    post_version = db.Column(db.Integer, nullable=False)
    post_ref = db.Column(db.String(160), nullable=False)
    post_kind = db.Column(db.String(16), nullable=True)
    encounter_guid = db.Column(db.String(36), nullable=True)
    care_unit_guid = db.Column(db.String(36), nullable=False, index=True)
    care_unit_name = db.Column(db.String(256), nullable=True)
    role = db.Column(db.String(64), nullable=False, index=True)    # widened by jrnl1065b
    sender_user_guid = db.Column(db.String(128), nullable=False)
    sender_display = db.Column(db.String(256), nullable=True)
    sender_role = db.Column(db.String(16), nullable=False)
    sender_unit_guid = db.Column(db.String(36), nullable=False)
    #: the post's `skapad` event in journal_provenance
    provenance_guid = db.Column(db.String(36), nullable=False)


class InboxEvent(db.Model):
    """A person marked an addressed post read or acknowledged (#1065).
    Status is COMPUTED from these rows; nothing is overwritten. One per
    (person, post version, event)."""
    __tablename__ = "inbox_event"
    __table_args__ = tuple(db.CheckConstraint(sql, name=name)
                           for name, sql in INBOX_EVENT_CHECKS) + (
        db.UniqueConstraint("user_guid", "post_ref", "event", name="uq_inbox_once"),
    )
    guid = db.Column(db.String(36), primary_key=True, default=_uuid)
    recorded_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)
    user_guid = db.Column(db.String(128), nullable=False, index=True)
    recipient_guid = db.Column(db.String(36), nullable=False, index=True)
    post_ref = db.Column(db.String(160), nullable=False)
    patient_guid = db.Column(db.String(36), nullable=False)
    event = db.Column(db.String(16), nullable=False)
    #: the affiliation the person acted under
    care_unit_guid = db.Column(db.String(36), nullable=False)
    role = db.Column(db.String(64), nullable=False)                 # widened by jrnl1065b
    session_id = db.Column(db.String(128), nullable=True)


append_only.install([JournalRecipient, InboxEvent])


class UserPreference(db.Model):
    """A person's own settings in dashboard (#1065, C7). Today one: whether
    the inbox is their START PAGE. Since #1067 the patient list is
    everyone's default and this is a choice for any care role with an
    address, made on the inbox page. A
    setting, not a record: updated in place, and every change is logged in
    dashboard_audit (action `inbox_start_page`)."""
    __tablename__ = "user_preference"
    user_guid = db.Column(db.String(128), primary_key=True)
    inbox_start = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=_now, onupdate=_now,
                           nullable=False)


#: B6: dashboard_audit is append-only too — the journal's write log lands
#: there, and no code updates or deletes a row (grep, 2026-11-27).
append_only.install([JournalCutover, DashboardAudit])

from app.journal import task_guard  # noqa: E402

task_guard.install(JournalTask)
