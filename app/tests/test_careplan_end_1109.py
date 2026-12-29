"""#1109: care ends/archives a vårdplan from the journal patient page.
request.pdhc is mocked at the dashboard client seam (request_client.build_client)."""
from __future__ import annotations

from app.services import request_client
from app.journal import vardplan
from app.tests.journal_harness import (  # noqa: F401 — fixtures
    app, jwho, as_user, client, csrf, professional, services, PATIENT)
from app.tests.test_journal_journal_1064 import world  # noqa: F401 — fixture

CP = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


class _FakeClient:
    def __init__(self, calls):
        self.calls = calls

    def end_care_plan(self, guid, *, status="completed", reason=None):
        self.calls.append((guid, status))
        return {"status": status, "service_requests_revoked": 1}


def _active_plan(monkeypatch):
    monkeypatch.setattr(vardplan, "active_care_plans",
                        lambda pg: vardplan.Plans(
                            plans=[{"guid": CP, "title": "Blodtryckskontroll"}]))


def test_panel_lists_active_plans_with_end_button(client, as_user, world, monkeypatch):
    as_user(professional("doctor"))
    _active_plan(monkeypatch)
    html = client.get(f"/journal/patient/{PATIENT}").get_data(as_text=True)
    assert "Aktiva vårdplaner" in html
    assert "Blodtryckskontroll" in html
    assert "Avsluta vårdplan" in html


def test_end_calls_request_and_redirects(client, as_user, world, monkeypatch):
    as_user(professional("doctor"))
    calls = []
    monkeypatch.setattr(request_client, "build_client", lambda: _FakeClient(calls))
    tok = csrf(client)
    r = client.post(f"/journal/patient/{PATIENT}/careplan/{CP}/end",
                    data={"csrf_token": tok, "status": "completed"})
    assert r.status_code in (302, 303), r.get_data(as_text=True)
    assert calls == [(CP, "completed")]


def test_end_requires_csrf_and_does_not_call_request(client, as_user, world, monkeypatch):
    as_user(professional("doctor"))
    called = []
    monkeypatch.setattr(request_client, "build_client", lambda: _FakeClient(called))
    r = client.post(f"/journal/patient/{PATIENT}/careplan/{CP}/end",
                    data={"status": "completed"})
    assert not called
    assert r.status_code in (302, 303, 400)
