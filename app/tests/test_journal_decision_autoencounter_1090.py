"""#1090: auto-vårdkontakt for a medical decision.

A decision may create its vårdkontakt in the SAME step — the mirror of the
vårdplan C1 flow (#1065) — so making a decision is never blocked by a missing
encounter. A sjuksköterska is still refused (operator 2026-11-25, #1057).

Through the real routes with the journal tests' fakes at the HTTP boundary.
Synthetic data only; no personnummer.
"""
from __future__ import annotations

import re

import pytest

from app.journal.models import JournalEvent
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    PATIENT, app, as_user, audit_rows, client, csrf, professional, services, jwho)
from app.tests.test_journal_journal_1064 import (  # noqa: F401 - fixtures
    doctor, last_target, new_encounter, nurse, world)
from app.tests.test_journal_decisions_1064 import (  # noqa: F401 - fixtures
    OBS, decisions_in_cdr, dworld, encounter, task)


def flat(r) -> str:
    return re.sub(r"\s+", " ", r.get_data(as_text=True))


def cdr_posts(w, rtype):
    return [c for c in w.cdr.writes() if c[0] == "POST" and c[1].endswith(f"/{rtype}")]


def post_decision_new(client, *, vardkontakt="ny", **form):
    """POST the standalone decision form (create_decision_any). Default form is
    a valid decision (a vidimerad OBS as underlag + a diagnosis) plus the
    fields for a NEW vårdkontakt."""
    tok = csrf(client)
    data = {"csrf_token": tok, "vardkontakt": vardkontakt,
            "summary": "Diabetes typ 2. Metformin. Nytt HbA1c om tre månader.",
            "description": "Förhöjt HbA1c", "underlag": [f"Observation/{OBS}/_history/1"],
            f"fynd::Observation/{OBS}/_history/1": "över målvärdet",
            "problem_codes": "5A11", "information": "Informerad om diagnosen.",
            "installning": "Vill börja med levnadsvanor.",
            "klass": "AMB", "start": "2026-11-30T09:00", "end": "", "reason_text": "Nybesök"}
    data.update(form)
    return client.post(f"/journal/patient/{PATIENT}/beslut", data=data)


def test_a_new_encounter_and_the_decision_in_one_step(client, as_user, dworld):
    task()
    as_user(doctor())
    r = post_decision_new(client)
    assert r.status_code == 303, flat(r)
    (enc_post,) = cdr_posts(dworld, "Encounter")
    assert enc_post[3]["status"] == "in-progress"              # no end: ongoing
    enc_ev = JournalEvent.query.filter_by(target_type="Encounter", activity="skapad").one()
    decs = decisions_in_cdr(dworld)
    assert len(decs) == 1
    (dec_id,) = decs
    body = dworld.cdr.store[("ClinicalImpression", dec_id)][0]
    assert body["encounter"] == {"reference": f"Encounter/{enc_ev.target_id}"}
    assert r.headers["Location"].endswith(f"#post-{dec_id}")
    row = audit_rows(action="journal_create_decision", outcome="served")[-1]
    assert row.detail["encounter_created"] == enc_ev.target_id


def test_on_an_ongoing_encounter_through_the_same_form(client, as_user, dworld):
    task()
    enc = encounter(client, as_user)            # one encounter exists
    as_user(doctor())
    r = post_decision_new(client, vardkontakt=enc)
    assert r.status_code == 303, flat(r)
    assert len(cdr_posts(dworld, "Encounter")) == 1            # no new encounter
    (dec_id,) = decisions_in_cdr(dworld)
    body = dworld.cdr.store[("ClinicalImpression", dec_id)][0]
    assert body["encounter"] == {"reference": f"Encounter/{enc}"}


@pytest.mark.parametrize("bad", ["", "not-a-guid"])
def test_a_bad_choice_is_refused(client, as_user, dworld, bad):
    as_user(doctor())
    assert post_decision_new(client, vardkontakt=bad).status_code == 400
    assert dworld.cdr.writes() == [] and JournalEvent.query.count() == 0


def test_a_sjukskoterska_is_refused_and_nothing_is_written(client, as_user, dworld):
    as_user(nurse())
    assert post_decision_new(client).status_code == 403
    assert dworld.cdr.writes() == [] and JournalEvent.query.count() == 0


def test_the_form_offers_ongoing_encounters_and_a_new_one(client, as_user, dworld):
    as_user(doctor())
    assert new_encounter(client, end="").status_code == 303    # ongoing
    ongoing = last_target("skapad").target_id
    html = flat(client.get(f"/journal/patient/{PATIENT}/beslut"))
    assert f'value="{ongoing}" checked' in html
    assert 'value="ny"' in html and 'name="klass"' in html
    page = flat(client.get(f"/journal/patient/{PATIENT}"))
    assert f"/journal/patient/{PATIENT}/beslut\"" in page       # reachable from the journal


def test_with_no_ongoing_encounter_new_is_preselected(client, as_user, dworld):
    as_user(doctor())
    html = flat(client.get(f"/journal/patient/{PATIENT}/beslut"))
    assert 'value="ny" checked' in html
