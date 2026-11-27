"""The journal's lifecycle rules (#1055, plan §4.3, D2, D5) — pure.

A post is one Encounter or ClinicalImpression in cdr1 with its versions, plus
record's events on those versions (journal_provenance). A signature belongs
to ONE version: correcting a post makes version n+1, which is unsigned until
someone signs it.

    create (skapad, v1) -> sign (signerad; läkare or sjuksköterska)
                        -> countersign (kontrasignerad; läkare only, on a
                           version signed by SOMEONE ELSE)
    correct (rattad)    -> new version, reason required, unsigned
    void (makulerad) / entered in error (felregistrerad)
                        -> new version with status entered-in-error, reason
                           required; afterwards NOTHING more can be done

Refusals are Swedish and name the rule. `refusal()` takes plain dicts so the
table in tests/test_journal.py runs without a database or HTTP, and so the
mutation controls can swap it for broken variants.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

CARE_ROLES = ("doctor", "nurse")
#: Operator decision 2026-11-25 (#1055): ONLY the post's author (the agent on
#: its `skapad` event) or an SU may correct, void or mark entered-in-error.
AUTHOR_ONLY = ("rattad", "makulerad", "felregistrerad")
MSG_AUTHOR_ONLY = ("Bara författaren eller en administratör (SU) kan rätta eller "
                   "makulera posten.")
VOIDING = ("makulerad", "felregistrerad")
#: #1057, operator decision 2026-11-25 (ratified): who may make — create,
#: sign, correct, void — a MEDICAL DECISION.
DECISION_ROLES = ("doctor", "su_admin")
MSG_DECISION_ROLE = ("Medicinska beslut fattas, signeras och ändras av läkare vid patientens "
                     "vårdenhet eller av en administratör (SU) – inte av sjuksköterskor "
                     "(operatörsbeslut 2026-11-25).")
ACTIONS = ("signerad", "kontrasignerad", "rattad", "makulerad", "felregistrerad", "note")
#: passive form, "Posten ... kan inte längre <x>"
ACTION_PASSIVE_SV = {"signerad": "signeras", "kontrasignerad": "kontrasigneras",
                     "rattad": "rättas", "makulerad": "makuleras",
                     "felregistrerad": "markeras som felregistrerad"}


@dataclass(frozen=True)
class Refusal:
    code: str
    message: str
    status: int = 409


def current_version(versions: Iterable[dict]) -> int:
    return max((int(v["version"]) for v in versions), default=0)


def voided_by(post: dict) -> Optional[dict]:
    """The event that voided the post, or a synthetic one when cdr says the
    current version is entered-in-error but record has no event for it."""
    for e in post.get("events") or []:
        if e["activity"] in VOIDING:
            return e
    vs = post.get("versions") or []
    if vs:
        cur = max(vs, key=lambda v: int(v["version"]))
        if cur.get("status") == "entered-in-error":
            return {"activity": "makulerad", "target_version": int(cur["version"]),
                    "agent_user_guid": None, "agent_display": None}
    return None


def _on(events, version: int, activity: str) -> list[dict]:
    return [e for e in events or [] if e["activity"] == activity
            and int(e["target_version"]) == int(version)]


def signing_state(events, version: int) -> dict:
    signed = _on(events, version, "signerad")
    counter = _on(events, version, "kontrasignerad")
    return {"signed_by": signed, "countersigned_by": counter}


def signing_label(events, version: int) -> str:
    st = signing_state(events, version)
    if not st["signed_by"]:
        return "osignerad"
    parts = ["signerad av " + ", ".join(e.get("agent_display") or "okänd"
                                         for e in st["signed_by"])]
    if st["countersigned_by"]:
        parts.append("kontrasignerad av " + ", ".join(e.get("agent_display") or "okänd"
                                                     for e in st["countersigned_by"]))
    return ", ".join(parts)


def refusal(action: str, post: dict, actor: dict, version: Optional[int]) -> Optional[Refusal]:
    """None = allowed. `post` = {type, versions:[{version,status}], events:[...]},
    `actor` = {user_guid, role}, `version` = the version the form acted on."""
    if action not in ACTIONS:
        return Refusal("unknown_action", "Okänd åtgärd.", 400)
    if post.get("kind") == "beslut":
        # Operator decision 2026-11-25 (#1057, ratified): a medical decision
        # is made by a läkare at the patient's unit or an SU; an SU signs it
        # too but never countersigns (D5).
        if actor.get("role") not in DECISION_ROLES:
            return Refusal("beslut_role", MSG_DECISION_ROLE, 403)
        if actor.get("role") == "su_admin" and action not in AUTHOR_ONLY + ("signerad",):
            return Refusal("role", "En administratör (SU) kan inte kontrasignera (D5).", 403)
        allowed_roles = DECISION_ROLES
    else:
        allowed_roles = CARE_ROLES + ("su_admin",) if action in AUTHOR_ONLY else CARE_ROLES
    if actor.get("role") not in allowed_roles:
        return Refusal("role", "Endast läkare och sjuksköterskor vid patientens vårdenhet "
                       "för journal (D5). En administratör (SU) kan rätta och makulera, "
                       "men inte skapa eller signera andra poster än medicinska beslut.", 403)
    if action == "note" and post.get("type") != "Encounter":
        return Refusal("note_needs_encounter",
                       "En journalanteckning skrivs på en vårdkontakt (D2).", 400)
    v = voided_by(post)
    if v is not None:
        what = "makulerad" if v["activity"] == "makulerad" else "felregistrerad"
        if action == "note":
            return Refusal("voided", f"Vårdkontakten är {what}; nya anteckningar kan inte "
                           "skrivas på den.")
        return Refusal("voided", f"Posten är {what} och kan inte längre "
                       f"{ACTION_PASSIVE_SV[action]}.")
    cur = current_version(post.get("versions") or [])
    if cur < 1:
        return Refusal("no_versions", "Posten finns inte i journaldatabasen.", 404)
    if action == "note":
        return None
    if version is None or int(version) != cur:
        return Refusal("stale_version",
                       f"Version {version} är inte den aktuella (aktuell är version {cur}). "
                       "En signering gäller alltid en viss version – ladda om sidan.")
    events = post.get("events") or []
    me = actor.get("user_guid")
    st = signing_state(events, cur)
    if action == "signerad":
        if any(e["agent_user_guid"] == me for e in st["signed_by"]):
            return Refusal("already_signed", f"Du har redan signerat version {cur}.")
        if st["signed_by"]:
            who = st["signed_by"][0].get("agent_display") or "någon annan"
            return Refusal("signed_by_other",
                           f"Version {cur} är redan signerad av {who}. "
                           "En läkare kan kontrasignera den i stället.")
        return None
    if action == "kontrasignerad":
        if actor.get("role") != "doctor":
            return Refusal("countersign_role", "Endast läkare får kontrasignera (D5).", 403)
        if not st["signed_by"]:
            return Refusal("not_signed", f"Version {cur} är inte signerad och kan därför "
                           "inte kontrasigneras.")
        if all(e["agent_user_guid"] == me for e in st["signed_by"]):
            return Refusal("own_signature", "Du kan inte kontrasignera din egen signering.")
        if any(e["agent_user_guid"] == me for e in st["countersigned_by"]):
            return Refusal("already_countersigned",
                           f"Du har redan kontrasignerat version {cur}.")
        return None
    # rattad, makulerad, felregistrerad: the author or an SU (reason: caller)
    if actor.get("role") != "su_admin" and author_of(post) != me:
        return Refusal("not_author", MSG_AUTHOR_ONLY, 403)
    return None


def author_of(post: dict) -> Optional[str]:
    """The user guid on the post's `skapad` event; None when record has none
    (then only an SU may correct or void)."""
    for e in post.get("events") or []:
        if e["activity"] == "skapad":
            return e.get("agent_user_guid")
    return None
