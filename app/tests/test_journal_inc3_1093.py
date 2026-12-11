"""#1093 inkrement 3: the "Att göra"-raden and the UX page furniture.

`todo_counts` is pure and total — every input may be None (eps/request down)
and the row then shows fewer items, never an error. The render test proves the
patient-top band, the todo row, the filter tabs and the osignerad pill reach the
page through the real route (so `signed_current` is wired on every post, not only
beslut).

Synthetic data only; no personnummer.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.journal import service
from app.tests.journal_harness import (  # noqa: F401 - fixtures
    PATIENT, app, as_user, client, csrf, services, jwho)
from app.tests.test_journal_journal_1064 import (  # noqa: F401 - fixtures
    act, doctor, last_target, new_encounter, page, world)


def _task(status):
    return {"task": SimpleNamespace(status=status)}


def _post(signed, voided=False, current=True, pid=None):
    out = {"current": {"version": 1} if current else None,
           "voided": voided, "signed_current": signed}
    if pid is not None:
        out["id"] = pid
    return out


# ----------------------------------------------------------- todo_counts (pure)

def test_todo_counts_counts_each_kind():
    jv = {
        "encounters": [
            {**_post(signed=False),                       # the vårdkontakt: unsigned -> 1
             "notes": [_post(signed=True)],               # signed note -> 0
             "decisions": [_post(signed=True, pid="d2")]},
        ],
        "orphan_notes": [_post(signed=False)],            # orphan unsigned note -> 1
        "decisions": [
            _post(signed=True, pid="d1"),                 # signed, no order -> 1
            _post(signed=True, pid="d2"),                 # signed, HAS an order -> 0
            _post(signed=False, pid="d3"),                # unsigned -> not "utan uppföljning"
        ],
    }
    vv = {"tasks": [_task("requested"), _task("requested"), _task("completed")]}
    orders = {"d2": [{"guid": "o1"}]}
    c = service.todo_counts(jv, vv, orders)
    assert c["vidimera"] == 2
    assert c["osignerat"] == 2          # the unsigned vårdkontakt + the orphan note
    assert c["beslut_utan_uppfoljning"] == 1   # d1 only (d2 has an order, d3 unsigned)
    assert c["total"] == 5


def test_todo_counts_tolerates_none():
    assert service.todo_counts(None, None, None) == {
        "vidimera": 0, "osignerat": 0, "beslut_utan_uppfoljning": 0, "total": 0}


def test_voided_is_never_osignerat_and_unfollowed_requires_signed():
    jv = {"encounters": [], "orphan_notes": [_post(signed=False, voided=True)],
          "decisions": [_post(signed=False, pid="d1")]}
    c = service.todo_counts(jv, {}, {})
    assert c["osignerat"] == 0                  # the only unsigned post is voided
    assert c["beslut_utan_uppfoljning"] == 0    # d1 is unsigned, so not yet "utan uppföljning"


# ------------------------------------------------------------- the page (render)

def test_the_page_shows_the_patient_top_band_and_osignerat(client, as_user, world):
    as_user(doctor())
    assert new_encounter(client).status_code == 303     # one unsigned vårdkontakt
    html = page(client)
    assert 'class="patient-top"' in html                # the band
    assert 'class="todo-row"' in html
    assert "osignerat" in html                          # the new encounter is unsigned
    assert 'class="jfilter"' in html                    # filter tabs
    assert "pill pill-warn" in html                     # the osignerad pill on the post


def test_signing_a_vardkontakt_clears_osignerat_and_turns_the_pill_green(
        client, as_user, world):
    # Proves signed_current is wired on a NON-beslut post: a signed vårdkontakt
    # must read as signed (pill-ok) and must NOT be counted as osignerat.
    as_user(doctor())
    assert new_encounter(client).status_code == 303
    enc = last_target("skapad").target_id
    assert act(client, "vardkontakt", enc, "signera", 1).status_code == 303
    html = page(client)
    assert "pill pill-ok" in html                       # the signerad pill
    assert "pill pill-warn" not in html                 # nothing unsigned left
    assert "Inget att åtgärda" in html                  # osignerat count is zero now
