"""#1104 — the dashboard "Anhöriga med läsrätt" panel on the patient page, and
the care-revoke route. eps is mocked at the dashboard client seam
(app.journal.anhoriga.load / .revoke), so these pin the dashboard behaviour.
"""
from __future__ import annotations

from app.journal import anhoriga
from app.journal.anhoriga import AnhorigaView
from app.tests.journal_harness import (  # noqa: F401 — fixtures
    app, jwho, as_user, client, csrf, professional, services, PATIENT)
from app.tests.test_journal_journal_1064 import world  # noqa: F401 — fixture

GRANT = "11111111-1111-4111-8111-111111111111"


def test_panel_lists_grants_with_revoke_and_log(client, as_user, world, monkeypatch):
    as_user(professional("doctor"))
    monkeypatch.setattr(anhoriga, "load", lambda pg: AnhorigaView(
        grants=[{"guid": GRANT, "proxy_label": "Mutter Eliasson",
                 "granted_at": "2026-12-16T10:11:40+00:00"}],
        log=[{"created_at": "2026-12-16T10:30:00+00:00",
              "event_type": "proxy_access_granted",
              "actor_guid": "1e96c736-95fc-446a-8dbc-2df13182a293"}]))
    html = client.get(f"/journal/patient/{PATIENT}").get_data(as_text=True)
    assert "Anhöriga med läsrätt" in html
    assert "Mutter Eliasson" in html
    assert "Dra in" in html
    assert "läste journalen" in html            # the access log rendered


def test_panel_says_none_when_no_grants(client, as_user, world, monkeypatch):
    as_user(professional("doctor"))
    monkeypatch.setattr(anhoriga, "load", lambda pg: AnhorigaView())
    html = client.get(f"/journal/patient/{PATIENT}").get_data(as_text=True)
    assert "Inga närstående har läsrätt" in html


def test_revoke_calls_eps_and_redirects(client, as_user, world, monkeypatch):
    as_user(professional("doctor"))
    calls = []
    monkeypatch.setattr(anhoriga, "revoke",
                        lambda pg, gg, reason=None: (calls.append((pg, gg)), (True, None))[1])
    tok = csrf(client)
    r = client.post(f"/journal/patient/{PATIENT}/anhoriga/{GRANT}/revoke",
                    data={"csrf_token": tok})
    assert r.status_code in (302, 303), r.get_data(as_text=True)
    assert calls == [(PATIENT, GRANT)]


def test_revoke_requires_csrf_and_does_not_call_eps(client, as_user, world, monkeypatch):
    as_user(professional("doctor"))
    called = []
    monkeypatch.setattr(anhoriga, "revoke",
                        lambda *a, **k: (called.append(1), (True, None))[1])
    r = client.post(f"/journal/patient/{PATIENT}/anhoriga/{GRANT}/revoke", data={})
    assert not called           # CSRF refused before eps is touched
    assert r.status_code in (302, 303, 400)
