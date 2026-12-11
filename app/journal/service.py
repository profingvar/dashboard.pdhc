"""Journal orchestration (#1055; moved from record.pdhc to dashboard.pdhc, #1064):
what the routes call. "record's events" below means the journal's own
journal_provenance rows, which now live in dashboard_db.

Order of checks on every WRITE (each refusal is Swedish and named):

  1. role      läkare or sjuksköterska at the patient's unit (D5); an SU reads
               but does not keep the journal
  2. D4        second factor verified on this login (sign, countersign,
               correct, void, felregistrera)
  3. post      the post belongs to this patient in record's own events
  4. spärr     eps care-access-check, reader = the professional's unit,
               author = the unit the post was written at — FAIL CLOSED
  5. versions  cdr1 _history (the truth about versions and status)
  6. rules     app/journal/rules.refusal (lifecycle, per version)
  7. reason    required for rattad, makulerad, felregistrerad
  8. cdr write (new version) where the action makes one
  9. event     one journal_provenance row on the version it concerns

READ: the post list comes from record's own `skapad` events, so the author
unit of every post is known BEFORE anything is read from cdr1, and posts at a
unit the reader may not see (spärr without nödöppning) are never fetched — they
are counted and named as hidden instead.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError

from app.journal.access import CARE_ROLES, affiliations, is_su, user_label
from app.journal import care_access, cdr, decision, rules, second_factor, vardplan
from app.journal.models import (ACTIVITY_SV, REASON_REQUIRED, ROLE_SV,
                                JournalEvent, JournalRecipient, db)

TZ = ZoneInfo("Europe/Stockholm")

#: URL slug <-> FHIR type. #1057: a medical decision is a ClinicalImpression
#: too; its slug is `beslut`. The URL slug is never trusted for the KIND of a
#: post — that comes from record's own events (post_kind, rec0004).
SLUGS = {"vardkontakt": "Encounter", "anteckning": "ClinicalImpression",
         "beslut": "ClinicalImpression"}
TYPE_SLUG = {"Encounter": "vardkontakt", "ClinicalImpression": "anteckning"}
TYPE_SV = {"Encounter": "Vårdkontakt", "ClinicalImpression": "Journalanteckning"}
KIND_SV = {decision.KIND: "Medicinskt beslut", vardplan.KIND: "Vårdplansnotering"}
#: URL action slug -> JournalAktivitet code
ACTION_SLUGS = {"signera": "signerad", "kontrasignera": "kontrasignerad", "ratta": "rattad",
                "makulera": "makulerad", "felregistrera": "felregistrerad"}

ENCOUNTER_CLASS = {
    "AMB": "Mottagningsbesök",
    "VR": "Distanskontakt (video eller telefon)",
    "HH": "Hembesök",
}
ACTCODE = "http://terminology.hl7.org/CodeSystem/v3-ActCode"
STATUS_SV = {"in-progress": "pågår", "completed": "avslutad", "planned": "planerad",
             "entered-in-error": "felaktig (makulerad eller felregistrerad)",
             "unknown": "okänd"}

MAX_TEXT = 20000


class JournalError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class Actor:
    user_guid: str
    display: str
    role: str                 # doctor | nurse | su_admin | ...
    unit_guid: str = ""
    unit_name: Optional[str] = None
    care_org: Optional[str] = None
    hsa_id: Optional[str] = None
    legitimation: Optional[str] = None
    session_id: Optional[str] = None
    su: bool = False

    @property
    def writes(self) -> bool:
        return self.role in CARE_ROLES and bool(self.unit_guid)


def actor_from(blob: dict, decision) -> Actor:
    unit = getattr(decision, "unit_guid", "") or ""
    aff = next((a for a in affiliations(blob) if a["care_unit_guid"] == unit), {})
    hsa = (blob or {}).get("hsa_id")
    return Actor(user_guid=str((blob or {}).get("user_guid") or ""),
                 display=user_label(blob), role=getattr(decision, "role", "") or "",
                 unit_guid=unit, unit_name=aff.get("care_unit_name"),
                 care_org=aff.get("care_organisation_guid"),
                 hsa_id=str(hsa).strip().upper()[:31] if hsa else None,
                 legitimation=(blob or {}).get("legitimation") or None,
                 session_id=(blob or {}).get("session_id"), su=is_su(blob))


# ---------------------------------------------------------------- time helpers

def parse_local(raw: str, *, required: bool, label: str) -> Optional[str]:
    """A form datetime-local (Swedish time) -> ISO 8601 with offset."""
    raw = (raw or "").strip()
    if not raw:
        if required:
            raise JournalError(400, "form", f"Ange {label}.")
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        raise JournalError(400, "form", f"{label[0].upper()}{label[1:]} är inte en giltig tid.")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.isoformat(timespec="seconds")


def sv_time(value) -> str:
    """ISO string or datetime -> 'YYYY-MM-DD HH:MM' Swedish time."""
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(TZ).strftime("%Y-%m-%d %H:%M")


def local_input(value) -> str:
    """ISO -> the value a datetime-local input shows (Swedish time)."""
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ).strftime("%Y-%m-%dT%H:%M")


# ---------------------------------------------------------------- FHIR bodies

def _with_care_plan(body: dict, care_plan_guid: Optional[str]) -> dict:
    """#1093: bind a resource to the patient's vårdplan via basedOn (cdr reads
    care_plan_guid from basedOn: CarePlan/<guid>). No-op when unbound."""
    if care_plan_guid:
        keep = [b for b in (body.get("basedOn") or [])
                if "CarePlan/" not in ((b or {}).get("reference") or "")]
        body["basedOn"] = keep + [{"reference": f"CarePlan/{care_plan_guid}"}]
    return body


def _careplan_ref(res: dict) -> Optional[str]:
    """#1093: the CarePlan guid a stored resource is basedOn (read side)."""
    for b in (res.get("basedOn") or []):
        r = ((b or {}).get("reference") or "")
        if r.startswith("CarePlan/"):
            return (r.split("/", 1)[1][:36] or "").lower() or None
    return None


def _validate_care_plan(patient: str, care_plan_guid: Optional[str]) -> None:
    """#1093: a chosen vårdplan must be one of the patient's ACTIVE CarePlans
    in request.pdhc. None (Ingen vårdplan) is always allowed."""
    if not care_plan_guid:
        return
    plans = vardplan.active_care_plans(patient)
    if plans.error:
        raise JournalError(503, "request_unavailable", plans.error)
    if care_plan_guid not in {p["guid"] for p in plans.plans}:
        raise JournalError(400, "care_plan", "Välj en aktiv vårdplan för patienten, "
                           "eller Ingen vårdplan.")


def encounter_body(patient: str, actor: Actor, *, klass: str, start: str,
                   end: Optional[str], reason_text: str,
                   care_plan_guid: Optional[str] = None) -> dict:
    if klass not in ENCOUNTER_CLASS:
        raise JournalError(400, "form", "Välj typ av vårdkontakt.")
    if end and end < start:
        raise JournalError(400, "form", "Sluttiden ligger före starttiden.")
    body = {
        "resourceType": "Encounter",
        "status": "completed" if end else "in-progress",
        "class": [{"coding": [{"system": ACTCODE, "code": klass,
                               "display": ENCOUNTER_CLASS[klass]}]}],
        "subject": {"reference": f"Patient/{patient}"},
        "serviceProvider": {"reference": f"Organization/{actor.unit_guid}",
                            **({"display": actor.unit_name} if actor.unit_name else {})},
        "participant": [{"actor": {"reference": f"Practitioner/{actor.user_guid}",
                                   "display": actor.display}}],
        # R5 name (the IG's JournalVardkontakt requires it). NOTE: cdr's
        # Encounter columns (period_start/effective_at) still read R4's
        # `period`, so they stay NULL for record's encounters until cdr reads
        # actualPeriod too — reported, not patched here (the body stays R5).
        "actualPeriod": {"start": start, **({"end": end} if end else {})},
    }
    if reason_text:
        body["reason"] = [{"value": [{"concept": {"text": reason_text}}]}]
    return _with_care_plan(body, care_plan_guid)


def note_body(patient: str, actor: Actor, *, encounter: str, text: str,
              effective: Optional[str] = None) -> dict:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {
        "resourceType": "ClinicalImpression",
        "status": "completed",
        "subject": {"reference": f"Patient/{patient}"},
        "encounter": {"reference": f"Encounter/{encounter}"},
        "effectiveDateTime": effective or now,
        "date": now,
        "performer": {"reference": f"Practitioner/{actor.user_guid}", "display": actor.display},
        "summary": text,
    }


def _strip_server_fields(resource: dict) -> dict:
    body = {k: v for k, v in resource.items() if k not in ("meta", "text")}
    return body


def _text_of(form, key: str, *, required: bool, label: str) -> str:
    t = (form.get(key) or "").replace("\r\n", "\n").strip()
    if required and not t:
        raise JournalError(400, "form", f"Skriv {label}.")
    if len(t) > MAX_TEXT:
        raise JournalError(400, "form", f"Texten är för lång (högst {MAX_TEXT} tecken).")
    return t


# ---------------------------------------------------------------- record's events

def _event_dict(e: JournalEvent) -> dict:
    return {"guid": e.guid, "activity": e.activity, "activity_sv": ACTIVITY_SV[e.activity],
            "target_version": e.target_version, "target_ref": e.target_ref,
            "agent_user_guid": e.agent_user_guid, "agent_display": e.agent_display,
            "agent_role": e.agent_role, "agent_role_sv": ROLE_SV.get(e.agent_role, e.agent_role),
            "agent_hsa_id": e.agent_hsa_id,
            "unit_name": e.unit_name or e.unit_guid or "ingen vårdenhet",
            "reason": e.reason, "recorded_at": e.recorded_at,
            "second_factor_method": e.second_factor_method, "post_kind": e.post_kind}


def _posts_index(patient: str) -> dict:
    """(type, id) -> {type, id, unit, org, encounter, events}, from record's events."""
    # Only record's own posts: a vidimering event (#1056) targets a cdr1
    # Observation that record did not author, and is shown with its task.
    rows = (JournalEvent.query.filter(JournalEvent.patient_guid == patient,
                                      JournalEvent.target_type.in_(tuple(TYPE_SV)))
            .order_by(JournalEvent.recorded_at.asc(), JournalEvent.guid.asc()).all())
    idx: dict = {}
    for e in rows:
        key = (e.target_type, e.target_id)
        p = idx.setdefault(key, {"type": e.target_type, "id": e.target_id, "unit": None,
                                 "unit_name": None, "org": None, "encounter": None,
                                 "kind": None, "events": []})
        if e.activity == "skapad":
            p["unit"], p["unit_name"], p["org"] = e.unit_guid, e.unit_name, e.care_organisation_guid
            p["encounter"] = e.encounter_guid
            p["kind"] = e.post_kind
        p["events"].append(_event_dict(e))
    return idx


def _access(patient: str, actor: Actor, unit: Optional[str], org: Optional[str]) \
        -> care_access.CareAccess:
    if actor.su:
        # Rule 24: an admin sees all. eps's check needs a reader unit, which an
        # SU does not have; SU never writes here (role check), only reads.
        return care_access.CareAccess(True, basis="su_admin")
    if not unit:
        raise care_access.Undetermined("post without author unit")
    try:
        return care_access.check(patient, reader_unit=actor.unit_guid, reader_org=actor.care_org,
                                 author_unit=unit, author_org=org)
    except care_access.PatientNotFound:
        raise JournalError(404, "patient_not_found",
                           "Patienten finns inte i patientregistret (eps).")
    except care_access.Undetermined:
        raise JournalError(503, "care_access_undetermined", care_access.MSG_UNDETERMINED)


def _break_glass(acc: care_access.CareAccess) -> Optional[str]:
    if acc.emergency:
        return f"Nödöppning i eps {acc.emergency_access_guid or ''}".strip()
    return None


def _versions(post: dict, actor: Actor, acc) -> list[dict]:
    try:
        return cdr.history(post["type"], post["id"], operator=actor.user_guid,
                           session_id=actor.session_id, break_glass_reason=_break_glass(acc))
    except cdr.CdrError as e:
        raise JournalError(e.status if e.status >= 500 else 503, "cdr", e.message)


# ---------------------------------------------------------------- read

def _summary(resource: dict, kind: Optional[str] = None) -> dict:
    if kind == decision.KIND:
        return decision.view(resource)
    if kind == vardplan.KIND:
        return vardplan.view(resource)
    if resource.get("resourceType") == "Encounter":
        cls = ((resource.get("class") or [{}])[0].get("coding") or [{}])[0]
        per = resource.get("actualPeriod") or resource.get("period") or {}
        reason = ""
        for r in resource.get("reason") or []:
            for v in r.get("value") or []:
                reason = reason or ((v.get("concept") or {}).get("text") or "")
        return {"klass": cls.get("code"), "klass_sv": ENCOUNTER_CLASS.get(cls.get("code"),
                                                                          cls.get("display") or ""),
                "start": per.get("start"), "end": per.get("end"), "text": reason}
    return {"text": resource.get("summary") or resource.get("description") or "",
            "start": resource.get("effectiveDateTime"), "end": None}


def _post_view(post: dict, versions: list[dict]) -> dict:
    events = post["events"]
    by_version = {}
    for e in events:
        by_version.setdefault(int(e["target_version"]), []).append(e)
    vviews = []
    for res in versions:
        n = int(res["meta"]["versionId"])
        vviews.append({
            "version": n, "status": res.get("status"),
            "status_sv": STATUS_SV.get(res.get("status"), res.get("status") or ""),
            "last_updated": (res.get("meta") or {}).get("lastUpdated"),
            "summary": _summary(res, post.get("kind")), "events": by_version.get(n, []),
            "signing": rules.signing_label(events, n),
            # A version cdr holds but record has no event for: written by a
            # call whose event row failed. Shown, never hidden.
            "orphan": not any(e["activity"] in ("skapad", "rattad", "makulerad",
                                                "felregistrerad") for e in by_version.get(n, [])),
        })
    rule_post = {"type": post["type"], "events": events, "kind": post.get("kind"),
                 "versions": [{"version": v["version"], "status": v["status"]} for v in vviews]}
    void = rules.voided_by(rule_post)
    cur = vviews[-1] if vviews else None
    kind = post.get("kind")
    out = {"type": post["type"], "kind": kind,
           "type_sv": KIND_SV.get(kind) or TYPE_SV[post["type"]],
           "slug": "beslut" if kind == decision.KIND else TYPE_SLUG[post["type"]],
           "id": post["id"], "unit_name": post["unit_name"] or post["unit"],
           "versions": vviews, "events": events, "current": cur,
           "author_guid": rules.author_of({"events": events}),
           "care_plan_guid": _careplan_ref(versions[-1]) if versions else None,
           "voided": void, "missing_in_cdr": not vviews, "notes": [], "decisions": []}
    # #1093 inkrement 3: signed-state on EVERY post (not only beslut) so the
    # "Att göra"-raden can count osignerat across kinds. Additive.
    out["signed_current"] = bool(cur and rules.signing_state(events, cur["version"])
                                 ["signed_by"])
    if kind == decision.KIND:
        # #1057: the refs of EVERY version, so a result cited only by an
        # earlier version still shows that decision
        out["cites"] = {}
        for res in versions:
            for ref in decision.cited_refs(res):
                out["cites"].setdefault(ref, int(res["meta"]["versionId"]))
    return out


def load(patient: str, actor: Actor) -> dict:
    """The journal for the patient page. Raises JournalError when it cannot be
    shown at all (eps or cdr not answering, cdr not configured)."""
    idx = _posts_index(patient)
    out = {"encounters": [], "orphan_notes": [], "hidden": {}, "posts": len(idx),
           "decisions": []}
    if not idx:
        return out
    cdr._config()   # refuse by name before anything else when unconfigured
    decisions: dict = {}
    visible = []
    for key, post in idx.items():
        akey = (post["unit"], post["org"])
        if akey not in decisions:
            decisions[akey] = _access(patient, actor, post["unit"], post["org"])
        acc = decisions[akey]
        if not acc.allowed:
            out["hidden"][acc.message] = out["hidden"].get(acc.message, 0) + 1
            continue
        visible.append((post, acc))
    views = {}
    for post, acc in visible:
        views[(post["type"], post["id"])] = (_post_view(post, _versions(post, actor, acc)), post)
    for (t, _i), (view, post) in views.items():
        if t == "Encounter":
            out["encounters"].append(view)
    by_enc = {v["id"]: v for v in out["encounters"]}
    for (t, _i), (view, post) in views.items():
        if t == "ClinicalImpression":
            enc = by_enc.get(post["encounter"])
            if view["kind"] == decision.KIND:
                out["decisions"].append(view)
                (enc["decisions"] if enc else out["orphan_notes"]).append(view)
            else:
                (enc["notes"] if enc else out["orphan_notes"]).append(view)
    # #1065: who each post was addressed to (functional addresses)
    from app.journal import address_roles
    ids = [i for (_t, i) in views]
    addr: dict = {}
    if ids:
        for rc in JournalRecipient.query.filter(JournalRecipient.post_id.in_(ids)).all():
            addr.setdefault(rc.post_id, []).append("@" + address_roles.label(rc.role))
    for (_t, i), (view, _p) in views.items():
        view["addresses"] = addr.get(i, [])
    out["encounters"].sort(key=lambda v: ((v["current"] or {}).get("summary", {}).get("start")
                                          or ""), reverse=True)
    # #1093 inkrement 2: group the vårdkontakter under their vårdplan so the
    # journal reads as ONE timeline per plan; unbound ("Utan vårdplan") last.
    def _start(e):
        return (e["current"] or {}).get("summary", {}).get("start") or ""
    groups: dict = {}
    for v in out["encounters"]:
        groups.setdefault(v.get("care_plan_guid"), []).append(v)
    planned = sorted((g for g in groups if g),
                     key=lambda g: max(_start(e) for e in groups[g]), reverse=True)
    out["plan_groups"] = [{"care_plan_guid": g, "encounters": groups[g]} for g in planned]
    if None in groups:
        out["plan_groups"].append({"care_plan_guid": None, "encounters": groups[None]})
    out["emergency"] = any(a.emergency for a in decisions.values())
    out["hidden_total"] = sum(out["hidden"].values())
    return out


def _all_post_views(journal_view: Optional[dict]) -> list[dict]:
    """Every post view on the page: each vårdkontakt, its notes and decisions,
    and the orphan notes. Pure, tolerant of a partial/empty view."""
    jv = journal_view or {}
    posts: list[dict] = []
    for e in jv.get("encounters") or []:
        posts.append(e)
        posts.extend(e.get("notes") or [])
        posts.extend(e.get("decisions") or [])
    posts.extend(jv.get("orphan_notes") or [])
    return posts


def todo_counts(journal_view: Optional[dict], vidimering_view: Optional[dict],
                orders_by_decision: Optional[dict]) -> dict:
    """#1093 inkrement 3: the "Att göra"-raden. Three counts the clinician can
    act on, derived from data already loaded for the page — no extra calls:

      vidimera   svar (vidimering tasks) still 'requested'
      osignerat  current posts, not voided, not yet signed
      beslut_utan_uppfoljning  signed, non-voided decisions with no order

    Pure and total: every input may be None (eps/request down) and the row
    then simply shows fewer items, never an error."""
    vv = vidimering_view or {}
    orders = orders_by_decision or {}
    vidimera = sum(1 for t in (vv.get("tasks") or [])
                   if getattr(t.get("task"), "status", None) == "requested")
    osignerat = sum(1 for p in _all_post_views(journal_view)
                    if p.get("current") and not p.get("voided")
                    and not p.get("signed_current"))
    beslut = sum(1 for d in (journal_view or {}).get("decisions") or []
                 if d.get("signed_current") and not d.get("voided")
                 and not orders.get(d["id"]))
    return {"vidimera": vidimera, "osignerat": osignerat,
            "beslut_utan_uppfoljning": beslut,
            "total": vidimera + osignerat + beslut}


@dataclass
class EncounterExport:
    """One vårdkontakt as the discharge report reads it (#1061): the CURRENT
    version of the encounter and of each post under it that the person may
    read, with the page's own view of each (signing, voiding). Posts behind a
    spärr are counted, never shown, never exported."""
    encounter: dict
    view: dict
    notes: list = field(default_factory=list)        # [(R5 resource, view)]
    decisions: list = field(default_factory=list)    # [(R5 resource, view)]
    hidden: int = 0
    emergency: bool = False


def encounter_export(patient: str, actor: Actor, encounter_id: str) -> EncounterExport:
    """Raises JournalError: 404 when the encounter is not record's or is
    voided, 403 when it is behind a spärr, 503 when cdr/eps do not answer."""
    idx = _posts_index(patient)
    post = idx.get(("Encounter", encounter_id))
    if post is None:
        raise JournalError(404, "no_such_encounter",
                           "Vårdkontakten finns inte i journalen för patienten.")
    cdr._config()
    accs: dict = {}

    def acc_for(p):
        k = (p["unit"], p["org"])
        if k not in accs:
            accs[k] = _access(patient, actor, p["unit"], p["org"])
        return accs[k]

    acc = acc_for(post)
    if not acc.allowed:
        raise JournalError(403, "sparr", acc.message)
    versions = _versions(post, actor, acc)
    view = _post_view(post, versions)
    if not versions or view["voided"]:
        raise JournalError(404, "no_such_encounter",
                           "Vårdkontakten är makulerad eller saknas i cdr1 och exporteras inte.")
    out = EncounterExport(encounter=versions[-1], view=view)
    for (t, _i), p in idx.items():
        if t != "ClinicalImpression" or p["encounter"] != encounter_id:
            continue
        a = acc_for(p)
        if not a.allowed:
            out.hidden += 1
            continue
        vs = _versions(p, actor, a)
        v = _post_view(p, vs)
        if not vs or v["voided"]:
            continue
        (out.decisions if v["kind"] == decision.KIND else out.notes).append((vs[-1], v))
    for lst in (out.notes, out.decisions):
        lst.sort(key=lambda rv: str(rv[0].get("effectiveDateTime") or ""))
    out.emergency = any(a.emergency for a in accs.values())
    return out


def provenance_bundle(patient: str, base_url: str) -> dict:
    rows = (JournalEvent.query.filter(JournalEvent.patient_guid == patient)
            .order_by(JournalEvent.recorded_at.asc(), JournalEvent.guid.asc()).all())
    return {"resourceType": "Bundle", "type": "searchset", "total": len(rows),
            "entry": [{"resource": r.to_fhir(base_url)} for r in rows]}


# ---------------------------------------------------------------- write

def _require_writer(actor: Actor, activity: str = "skapad"):
    # Operator 2026-11-25: an SU may correct, void and felregistrera (only
    # those); everything else is läkare/sjuksköterska at the patient's unit.
    if actor.su and activity in rules.AUTHOR_ONLY:
        return
    if actor.su and activity == "signerad":
        # #1057: an SU signs a MEDICAL DECISION (operator 2026-11-25);
        # rules.refusal refuses it on any other post, by the post's kind.
        return
    if not actor.writes:
        raise JournalError(403, "role", "Endast läkare och sjuksköterskor vid patientens "
                           "vårdenhet för journal (D5). En administratör (SU) kan läsa, och "
                           "rätta eller makulera, men inte skapa eller signera.")


def _second_factor(blob: dict, activity: str) -> second_factor.SecondFactor:
    if activity not in second_factor.REQUIRED_FOR:
        return second_factor.SecondFactor(True)
    sf = second_factor.check(blob)
    if not sf.ok:
        raise JournalError(403, "second_factor", sf.message)
    return sf


def _record(patient: str, actor: Actor, *, activity: str, rtype: str, rid: str, version: int,
            encounter: Optional[str], reason: Optional[str],
            sf: second_factor.SecondFactor, post_kind: Optional[str] = None,
            unit: Optional[tuple] = None, addresses: tuple = ()) -> JournalEvent:
    # `unit` (#1057): (guid, name, org) of the post when the actor has none —
    # an SU creating a decision writes it at its encounter's unit, so the
    # post has an author unit for eps's spärr check like every other post.
    unit_guid, unit_name, org = unit or (actor.unit_guid or None, actor.unit_name,
                                         actor.care_org)
    ev = JournalEvent(
        activity=activity, target_type=rtype, target_id=rid, target_version=int(version),
        target_ref=f"{rtype}/{rid}/_history/{int(version)}", patient_guid=patient,
        encounter_guid=encounter, agent_user_guid=actor.user_guid,
        agent_display=actor.display or None, agent_role=actor.role,
        agent_hsa_id=actor.hsa_id, agent_legitimation=actor.legitimation,
        unit_guid=unit_guid, unit_name=unit_name,
        care_organisation_guid=org, reason=reason or None,
        second_factor_method=sf.method, second_factor_verified_at=sf.verified_at,
        session_id=actor.session_id, post_kind=post_kind,
        recorded_at=datetime.now(timezone.utc))   # server time, never the client's
    try:
        db.session.add(ev)
        # #1065: the functional addresses go in the SAME commit as the post's
        # `skapad` event — a post is never saved with half its addresses.
        if addresses:
            db.session.flush()            # ev.guid, which each address names
        for role in addresses:
            db.session.add(JournalRecipient(
                patient_guid=patient, post_type=rtype, post_id=rid,
                post_version=int(version), post_ref=ev.target_ref, post_kind=post_kind,
                encounter_guid=encounter, care_unit_guid=unit_guid,
                care_unit_name=unit_name, role=role, sender_user_guid=actor.user_guid,
                sender_display=actor.display or None, sender_role=actor.role,
                sender_unit_guid=unit_guid, provenance_guid=ev.guid))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise JournalError(409, "event_conflict",
                           "Händelsen finns redan registrerad (samma person, samma version). "
                           "Ladda om sidan.")
    return ev


def _cdr_write(fn, *args, actor: Actor, patient_unit: Optional[str] = None,
               **kw) -> cdr.Written:
    # cdr needs the patient's unit (Rule 24). A professional acts from it; an
    # SU has no unit, so the unit the post was written at is used.
    unit = actor.unit_guid or patient_unit
    if not unit:
        raise JournalError(409, "no_unit", "Postens vårdenhet är okänd; den kan inte ändras.")
    try:
        return fn(*args, operator=actor.user_guid, role=actor.role,
                  patient_unit=unit, session_id=actor.session_id, **kw)
    except cdr.Refused as e:
        raise JournalError(409 if e.status in (409, 412) else 422, "cdr_refused", e.message)
    except cdr.CdrError as e:
        raise JournalError(503, "cdr", e.message)


def _encounter_fields(form) -> dict:
    return {"klass": (form.get("klass") or "").strip(),
            "start": parse_local(form.get("start"), required=True, label="starttid"),
            "end": parse_local(form.get("end"), required=False, label="sluttid"),
            "reason_text": _text_of(form, "reason_text", required=False, label="kontaktorsak"),
            # #1093: a chosen vårdplan binds the vårdkontakt (empty = Ingen vårdplan).
            "care_plan_guid": (form.get("care_plan_guid") or "").strip().lower() or None}


def create_encounter(patient: str, actor: Actor, blob: dict, form) -> JournalEvent:
    _require_writer(actor)
    sf = _second_factor(blob, "skapad")
    fields = _encounter_fields(form)
    _validate_care_plan(patient, fields["care_plan_guid"])
    acc = _access(patient, actor, actor.unit_guid, actor.care_org)
    if not acc.allowed:
        raise JournalError(403, "care_access", acc.message)
    try:
        cdr.check_configured()
    except cdr.NotConfigured as e:
        raise JournalError(503, "cdr_not_configured", e.message)
    w = _cdr_write(cdr.create, "Encounter", encounter_body(patient, actor, **fields), actor=actor)
    return _record(patient, actor, activity="skapad", rtype="Encounter", rid=w.id,
                   version=w.version, encounter=w.id, reason=None, sf=sf)


def _load_post(patient: str, actor: Actor, rtype: str, rid: str):
    post = _posts_index(patient).get((rtype, rid))
    if post is None:
        raise JournalError(404, "no_post", "Posten finns inte i journalen för den här patienten.")
    acc = _access(patient, actor, post["unit"], post["org"])
    if not acc.allowed:
        raise JournalError(403, "care_access", acc.message)
    versions = _versions(post, actor, acc)
    return post, versions


def _rule_post(post: dict, versions: list[dict]) -> dict:
    return {"type": post["type"], "events": post["events"], "kind": post.get("kind"),
            "versions": [{"version": int(r["meta"]["versionId"]), "status": r.get("status")}
                         for r in versions]}


def addresses_of(form) -> tuple:
    """#1065: the functional addresses chosen in a note form — the care roles
    in sso's role register (C3, app/journal/address_roles.py), at the unit
    the note is written at (C4: no other unit). An unknown role is refused,
    never dropped silently."""
    from app.journal import address_roles
    chosen = [str(r).strip() for r in form.getlist("adress")] if hasattr(form, "getlist") \
        else list(form.get("adress") or [])
    if not chosen:
        return ()
    reg = address_roles.register()
    bad = [r for r in chosen if r not in reg.codes]
    if bad:
        raise JournalError(400, "form", "Okänd adress: " + ", ".join(bad) + ". Välj bland "
                           + ", ".join("@" + sv for _c, sv in reg.roles) + ".")
    return tuple(c for c in reg.codes if c in chosen)


def create_note(patient: str, actor: Actor, blob: dict, encounter_id: str, form) -> JournalEvent:
    _require_writer(actor)
    sf = _second_factor(blob, "skapad")
    text = _text_of(form, "text", required=True, label="anteckningen")
    addresses = addresses_of(form)
    post, versions = _load_post(patient, actor, "Encounter", encounter_id)
    r = rules.refusal("note", _rule_post(post, versions),
                      {"user_guid": actor.user_guid, "role": actor.role}, None)
    if r:
        raise JournalError(r.status, r.code, r.message)
    w = _cdr_write(cdr.create, "ClinicalImpression",
                   note_body(patient, actor, encounter=encounter_id, text=text), actor=actor)
    return _record(patient, actor, activity="skapad", rtype="ClinicalImpression", rid=w.id,
                   version=w.version, encounter=encounter_id, reason=None, sf=sf,
                   addresses=addresses)


def _chosen_plan(form, patient: str) -> dict:
    try:
        return vardplan.chosen_plan(form, patient)
    except ValueError as e:
        raise JournalError(400, "care_plan", str(e))
    except LookupError as e:
        raise JournalError(503, "request_unavailable", str(e))


def create_vardplan(patient: str, actor: Actor, blob: dict, encounter_id: str,
                    form, *, plan: Optional[dict] = None) -> JournalEvent:
    """#1065 step 8: a care-plan note on a vårdkontakt (C1). The same checks
    as a note, plus: the chosen care plan must be one of the patient's ACTIVE
    CarePlans in request.pdhc, re-read now with the person's bearer (`plan`:
    already re-read by the caller, create_vardplan_with_encounter)."""
    _require_writer(actor)
    sf = _second_factor(blob, "skapad")
    text = _text_of(form, "text", required=True, label="vårdplansnoteringen")
    addresses = addresses_of(form)
    post, versions = _load_post(patient, actor, "Encounter", encounter_id)
    r = rules.refusal("note", _rule_post(post, versions),
                      {"user_guid": actor.user_guid, "role": actor.role}, None)
    if r:
        raise JournalError(r.status, r.code, r.message.replace("anteckningar",
                                                               "vårdplansnoteringar"))
    if plan is None:
        plan = _chosen_plan(form, patient)
    body = vardplan.body(note_body(patient, actor, encounter=encounter_id, text=text), plan)
    w = _cdr_write(cdr.create, "ClinicalImpression", body, actor=actor)
    return _record(patient, actor, activity="skapad", rtype="ClinicalImpression", rid=w.id,
                   version=w.version, encounter=encounter_id, reason=None, sf=sf,
                   post_kind=vardplan.KIND, addresses=addresses)


class EncounterCreatedNoteFailed(JournalError):
    """C1: the vårdkontakt was created in the same step as a care-plan note,
    and then the NOTE failed. The two are separate writes to cdr1 (the record
    door has no transaction across resources), so the encounter is NOT rolled
    back: it stays as an unsigned version 1 with its own journal_provenance
    row (and the route's log row names it), and the person is told so by name
    — never left to find an unexplained vårdkontakt in the journal."""

    def __init__(self, encounter: JournalEvent, cause: JournalError):
        self.encounter, self.cause = encounter, cause
        super().__init__(cause.status, "vardplan_failed_after_encounter", (
            f"Vårdkontakten registrerades (id {encounter.target_id[:8]}, version 1, osignerad), "
            f"men vårdplansnoteringen sparades inte: {cause.message} Vårdkontakten finns kvar i "
            "journalen; skriv vårdplansnoteringen på den, eller makulera den om den inte "
            "behövs."))


def create_vardplan_with_encounter(patient: str, actor: Actor, blob: dict,
                                   form) -> tuple[JournalEvent, JournalEvent]:
    """#1065 C1: a NEW vårdkontakt and a care-plan note on it, in one step, so
    a care-plan note is never blocked by a missing encounter.

    Everything that can be refused WITHOUT writing is checked first — role
    (D5), second factor (D4), the note's text and addresses, the encounter's
    fields, the care plan (re-read from request) — so an ordinary refusal
    leaves no encounter behind. Then the encounter is created exactly as
    create_encounter does (spärr, cdr1 through the door, its own event), then
    the note on it. If the NOTE fails after that, EncounterCreatedNoteFailed
    names the encounter that remains. Returns (encounter event, note event)."""
    _require_writer(actor)
    _second_factor(blob, "skapad")
    _text_of(form, "text", required=True, label="vårdplansnoteringen")
    addresses_of(form)
    fields = _encounter_fields(form)
    encounter_body(patient, actor, **fields)          # class and times, refused by name
    plan = _chosen_plan(form, patient)
    enc = create_encounter(patient, actor, blob, form)
    try:
        note = create_vardplan(patient, actor, blob, enc.target_id, form, plan=plan)
    except JournalError as e:
        raise EncounterCreatedNoteFailed(enc, e)
    return enc, note


class EncounterCreatedDecisionFailed(JournalError):
    """#1090 (auto-vårdkontakt): the vårdkontakt was created in the same step
    as a medical decision, and then the DECISION failed. Like
    EncounterCreatedNoteFailed: the two are separate cdr1 writes with no
    transaction across them, so the encounter is NOT rolled back — it stays as
    an unsigned version 1 with its own journal_provenance row, and the person
    is told so by name rather than left with an unexplained vårdkontakt."""

    def __init__(self, encounter: JournalEvent, cause: JournalError):
        self.encounter, self.cause = encounter, cause
        super().__init__(cause.status, "beslut_failed_after_encounter", (
            f"Vårdkontakten registrerades (id {encounter.target_id[:8]}, version 1, osignerad), "
            f"men det medicinska beslutet sparades inte: {cause.message} Vårdkontakten finns kvar "
            "i journalen; fatta beslutet på den, eller makulera den om den inte behövs."))


def create_decision_with_encounter(patient: str, actor: Actor, blob: dict,
                                   form) -> tuple[JournalEvent, JournalEvent]:
    """#1090: a NEW vårdkontakt and a medical decision on it in one step, so a
    decision is never blocked by a missing encounter — the mirror of
    create_vardplan_with_encounter.

    Everything refusable WITHOUT writing is checked first — decider role (D2),
    second factor (D4), the decision form, the encounter's fields — so an
    ordinary refusal leaves no encounter behind. Then the encounter is created
    exactly as create_encounter does, then the decision on it. If the DECISION
    fails after that, EncounterCreatedDecisionFailed names the encounter that
    remains. Returns (encounter event, decision event)."""
    _require_decider(actor)
    _second_factor(blob, "skapad")
    try:
        decision.parse_form(form, parse_local=parse_local)   # a bad decision form, refused first
    except decision.DecisionError as e:
        raise _derr(e)
    fields = _encounter_fields(form)
    encounter_body(patient, actor, **fields)                 # class and times, refused by name
    enc = create_encounter(patient, actor, blob, form)
    try:
        ev = create_decision(patient, actor, blob, enc.target_id, form)
    except JournalError as e:
        raise EncounterCreatedDecisionFailed(enc, e)
    return enc, ev


def ongoing_encounters(patient: str, actor: Actor, include: Optional[str] = None) -> list[dict]:
    """C1: the vårdkontakter offered for a care-plan note: those still going
    on (in-progress, not voided), as shown on the journal page — so spärr per
    reader applies — plus `include` (the one the person came from) if it is
    visible and not voided. Newest first. The note's own checks (D2, rules)
    are made again on save; this is only the offer."""
    out = []
    for enc in load(patient, actor)["encounters"]:
        cur = enc.get("current") or {}
        if enc.get("voided") or not cur:
            continue
        if cur.get("status") != "in-progress" and enc["id"] != include:
            continue
        s = cur.get("summary") or {}
        out.append({"id": enc["id"], "klass_sv": s.get("klass_sv") or "",
                    "start": s.get("start"), "reason": s.get("text") or "",
                    "unit_name": enc.get("unit_name"),
                    "ongoing": cur.get("status") == "in-progress"})
    return out


def act(patient: str, actor: Actor, blob: dict, rtype: str, rid: str, activity: str,
        form) -> JournalEvent:
    """sign / countersign / correct / void / felregistrera one post."""
    _require_writer(actor, activity)
    sf = _second_factor(blob, activity)
    try:
        version = int(form.get("version") or "")
    except ValueError:
        version = None
    reason = _text_of(form, "reason", required=False, label="skäl")
    post, versions = _load_post(patient, actor, rtype, rid)
    r = rules.refusal(activity, _rule_post(post, versions),
                      {"user_guid": actor.user_guid, "role": actor.role}, version)
    if r:
        raise JournalError(r.status, r.code, r.message)
    if activity in REASON_REQUIRED and not reason:
        raise JournalError(400, "reason_required", {
            "rattad": "Ange skäl till rättelsen.",
            "makulerad": "Ange skäl till makuleringen.",
            "felregistrerad": "Ange varför posten är felregistrerad."}[activity])
    enc = post["encounter"]
    kind = post.get("kind")
    if activity in ("signerad", "kontrasignerad"):
        return _record(patient, actor, activity=activity, rtype=rtype, rid=rid,
                       version=version, encounter=enc, reason=reason or None, sf=sf,
                       post_kind=kind)
    current = versions[-1]
    body = _strip_server_fields(current)
    if activity == "rattad":
        if rtype == "Encounter":
            f = _encounter_fields(form)
            new = encounter_body(patient, actor, **f)
            # keep who/where the contact was; a correction changes its content
            new["serviceProvider"] = body.get("serviceProvider", new["serviceProvider"])
            new["participant"] = body.get("participant", new["participant"])
        elif kind == decision.KIND:
            # #1057: a correction changes the decision's TEXT (summary,
            # heading, information to the patient, inställning); its underlag,
            # findings and diagnoses stay — new underlag is a new decision.
            new = dict(body)
            new["summary"] = _text_of(form, "summary", required=True,
                                      label="bedömning och beslut")
            desc = _text_of(form, "description", required=False, label="rubrik")
            if desc:
                new["description"] = desc
            else:
                new.pop("description", None)
            info = _text_of(form, "information", required=False, label="information")
            inst = _text_of(form, "installning", required=False, label="inställning")
            if inst and not info:
                raise JournalError(400, "form", "Ange vilken information patienten fått när du "
                                   "anger patientens inställning.")
            decision.set_patient_info(new, info, inst)
            new["meta"] = {"profile": [decision.PROFILE]}
        else:
            new = dict(body)
            new["summary"] = _text_of(form, "text", required=True, label="anteckningen")
        new["id"] = rid
        if _summary(new, kind) == _summary(body, kind) and new.get("status") == body.get("status"):
            raise JournalError(400, "no_change", "Rättelsen ändrar ingenting i posten.")
        body = new
    else:   # makulerad, felregistrerad
        body["status"] = "entered-in-error"
        if kind == decision.KIND:
            body["meta"] = {"profile": [decision.PROFILE]}
    w = _cdr_write(cdr.update, rtype, rid, body, current_version=version, actor=actor,
                   patient_unit=post["unit"])
    return _record(patient, actor, activity=activity, rtype=rtype, rid=rid, version=w.version,
                   encounter=enc, reason=reason, sf=sf, post_kind=kind)


# ---------------------------------------------------------------- #1057 decisions

def _require_decider(actor: Actor) -> None:
    """Operator decision 2026-11-25 (ratified): a läkare at the patient's unit
    or an SU makes a medical decision and the order that follows from it."""
    if not decision.may_decide(actor):
        raise JournalError(403, "beslut_role", decision.MSG_WHO)


def _derr(e: "decision.DecisionError") -> JournalError:
    return JournalError(e.status, e.code, e.message)


def underlag_options(patient: str, actor: Actor, journal_view: Optional[dict],
                     tasks_view: Optional[dict]) -> dict:
    """What a decision may rest on, from what the reader may already see:
    the patient's VIDIMERADE results (completed tasks, behind the spärr check
    of app/vidimering/service.for_patient) and the current version of every
    visible journal post. Labels only for the form; the server re-checks
    every chosen ref (`_check_underlag`)."""
    results = []
    for t in (tasks_view or {}).get("tasks") or []:
        task = t["task"]
        if task.status != "completed":
            continue
        ev = t.get("event")
        results.append({
            "ref": task.focus_ref,
            "label": f"{t['term']} {t['value']}".strip(),
            "version": task.focus_version, "corrected": task.focus_version > 1,
            "vidimerad": (f"vidimerad {t['completed']} av "
                          f"{(ev.agent_display if ev else None) or 'okänd'}"),
            "service_request_guid": task.service_request_guid})
    posts = []
    for enc in (journal_view or {}).get("encounters") or []:
        for p in [enc] + enc["notes"] + enc["decisions"]:
            if p["current"] and not p["voided"]:
                posts.append({"ref": f"{p['type']}/{p['id']}/_history/{p['current']['version']}",
                              "label": f"{p['type_sv']} version {p['current']['version']}: "
                                       f"{(p['current']['summary'].get('text') or '')[:80]}"})
    return {"results": results, "posts": posts}


def _check_underlag(patient: str, actor: Actor, refs: list[str]) -> dict:
    """ref -> label. An Observation version must be a VIDIMERAD result of
    this patient the reader may see; a journal post must be this patient's,
    visible to the reader, and hold that version in cdr1."""
    from app.journal.models import JournalTask
    from app.vidimering import service as vidimering
    labels: dict = {}
    obs = [r for r in refs if r.startswith("Observation/")]
    if obs:
        seen = {t["task"].focus_ref: t for t in vidimering.for_patient(patient, actor)["tasks"]
                if t["task"].status == "completed"}
        for r in obs:
            t = seen.get(r)
            if t is None:
                known = JournalTask.query.filter_by(focus_ref=r, patient_guid=patient).first()
                raise JournalError(400, "underlag", (
                    f"{r} är inte vidimerat ännu – vidimera svaret först." if known and
                    known.status == "requested" else
                    f"{r} är inte ett vidimerat svar för patienten som du kan se."))
            labels[r] = f"{t['term']} {t['value']}".strip()
    idx = _posts_index(patient)
    for r in refs:
        if r.startswith("Observation/"):
            continue
        rtype, rid, ver = decision.parse_ref(r)
        post = idx.get((rtype, rid))
        if post is None:
            raise JournalError(400, "underlag", f"{r} är inte en journalpost för patienten.")
        acc = _access(patient, actor, post["unit"], post["org"])
        if not acc.allowed:
            raise JournalError(403, "care_access", acc.message)
        have = {int(v["meta"]["versionId"]) for v in _versions(post, actor, acc)}
        if ver not in have:
            raise JournalError(400, "underlag", f"{r}: versionen finns inte i cdr1.")
        labels[r] = f"{KIND_SV.get(post.get('kind')) or TYPE_SV[rtype]} version {ver}"
    return labels


def create_decision(patient: str, actor: Actor, blob: dict, encounter_id: str,
                    form) -> JournalEvent:
    """A medical decision on a vårdkontakt (D2). See app/journal/decision.py
    for the order of writes."""
    _require_decider(actor)
    sf = _second_factor(blob, "skapad")
    try:
        f = decision.parse_form(form, parse_local=parse_local)
    except decision.DecisionError as e:
        raise _derr(e)
    enc_post, enc_versions = _load_post(patient, actor, "Encounter", encounter_id)
    r = rules.refusal("note", _rule_post(enc_post, enc_versions),
                      {"user_guid": actor.user_guid,
                       "role": "doctor" if actor.su else actor.role}, None)
    if r:
        raise JournalError(r.status, r.code, r.message.replace("anteckningar", "beslut"))
    unit = enc_post["unit"]
    if not unit:
        raise JournalError(409, "no_unit", "Vårdkontaktens vårdenhet är okänd.")
    try:
        cdr.check_configured()
    except cdr.NotConfigured as e:
        raise JournalError(503, "cdr_not_configured", e.message)
    labels = _check_underlag(patient, actor, f.underlag)
    ci_id = decision.new_id()
    conditions: list = []
    try:
        decision.validate_codes(f.codes)
        onset = f.effective or datetime.now(timezone.utc).isoformat(timespec="seconds")
        for code in f.codes:
            conditions.append(decision.create_condition(
                code, patient=patient, patient_unit=unit, onset=onset, ci_id=ci_id,
                encounter=encounter_id))
    except decision.DecisionError as e:
        if conditions:
            e.message += (" Redan registrerade diagnoser (cdr2): "
                          + ", ".join(f"Condition/{c['id']}" for c in conditions)
                          + f" – de pekar på beslutet {ci_id}, som INTE sparades.")
        raise _derr(e)
    resource = decision.body(patient, actor, ci_id=ci_id, encounter=encounter_id, f=f,
                             labels=labels, conditions=conditions)
    # #1093: the decision is bound to the same vårdplan as its vårdkontakt.
    care_plan = (form.get("care_plan_guid") or "").strip().lower() or None
    _validate_care_plan(patient, care_plan)
    _with_care_plan(resource, care_plan)
    try:
        w = _cdr_write(cdr.create, "ClinicalImpression", resource, actor=actor,
                       patient_unit=unit)
    except JournalError as e:
        if conditions:
            e.message += (" Diagnoserna registrerades i cdr2 ("
                          + ", ".join(f"Condition/{c['id']}" for c in conditions)
                          + f") och pekar på beslutet {ci_id}, som inte sparades.")
        raise
    if w.id != ci_id:
        raise JournalError(502, "cdr", f"cdr1 gav beslutet id {w.id}, inte {ci_id}.")
    su_unit = (unit, enc_post["unit_name"], enc_post["org"]) if actor.su else None
    return _record(patient, actor, activity="skapad", rtype="ClinicalImpression", rid=w.id,
                   version=w.version, encounter=encounter_id, reason=None, sf=sf,
                   post_kind=decision.KIND, unit=su_unit)


def order_from_decision(patient: str, actor: Actor, decision_id: str, form) -> dict:
    """A DRAFT order in request.pdhc with supportingInfo -> the decision's
    current, SIGNED version. Returns request's order (its guid)."""
    _require_decider(actor)
    post, versions = _load_post(patient, actor, "ClinicalImpression", decision_id)
    if post.get("kind") != decision.KIND:
        raise JournalError(400, "not_decision", "Beställningar görs från ett medicinskt beslut, "
                           "inte från en anteckning.")
    rp = _rule_post(post, versions)
    if rules.voided_by(rp) is not None:
        raise JournalError(409, "voided", "Beslutet är makulerat eller felregistrerat; ingen "
                           "beställning kan göras från det.")
    cur = rules.current_version(rp["versions"])
    try:
        version = int(form.get("version") or "")
    except ValueError:
        version = None
    if version != cur:
        raise JournalError(409, "stale_version", f"Beslutet har ändrats (aktuell version är "
                           f"{cur}). Ladda om sidan.")
    if not rules.signing_state(post["events"], cur)["signed_by"]:
        raise JournalError(409, "unsigned", f"Signera beslutet (version {cur}) innan du "
                           "beställer utifrån det.")
    pd = (form.get("plan_definition_guid") or "").strip()
    try:
        import uuid as _uuid
        pd = str(_uuid.UUID(pd))
    except ValueError:
        raise JournalError(400, "form", "Välj vad som ska beställas.")
    reason = _text_of(form, "reason_text", required=True, label="frågeställning")
    notes = _text_of(form, "notes", required=False, label="kommentar")
    try:
        return decision.create_order(
            patient=patient, plan_definition_guid=pd, encounter=post["encounter"],
            ci_ref=f"ClinicalImpression/{decision_id}/_history/{cur}", reason=reason,
            notes=notes, requesting_unit=None if actor.su else actor.unit_guid)
    except decision.DecisionError as e:
        raise _derr(e)
