"""#1070: after a review decision dashboard asks eps to bring what care
endorsed onto the patient card NOW (operator 2026-12-02: the card is STATE),
with the clinician's bearer; fail-soft, eps's cron catches up."""
from __future__ import annotations

import pytest
import requests

from app.tests.test_eps_review_1044 import (P1, R1, TOKEN, _Resp, _decide,  # noqa: F401
                                            app, c, up)

EPS = "https://eps.test"


@pytest.fixture
def eps(app, up, monkeypatch):
    app.config["EPS_BASE_URL"] = EPS
    app.config["IPS_BASE_URL"] = EPS
    calls, status = [], [200]
    cdr_post = up.post

    def post(url, headers=None, json=None, timeout=None, **kw):
        if url.startswith(EPS):
            calls.append({"url": url, "auth": (headers or {}).get("Authorization"),
                          "json": json})
            return _Resp(status[0], {"created": 1})
        return cdr_post(url, headers=headers, json=json, timeout=timeout, **kw)
    monkeypatch.setattr(requests, "post", post)
    return {"calls": calls, "status": status}


def test_an_approval_tells_eps_to_refresh_the_card(c, up, eps):
    r = _decide(c, R1, action="approve")
    assert r.status_code == 303
    assert [x["url"] for x in eps["calls"]] == [
        f"{EPS}/api/v1/patients/{P1}/patient-reported/sync-from-cdr"]
    assert eps["calls"][0]["auth"] == f"Bearer {TOKEN}" and eps["calls"][0]["json"] == {}
    html = c.get("/eps-granskning").get_data(as_text=True)
    assert "Svaret är godkänt" in html and "inom tio minuter" not in html


def test_eps_failing_never_undoes_the_decision_and_says_when(c, up, eps):
    eps["status"][0] = 502
    r = _decide(c, R1, action="approve")
    assert r.status_code == 303 and len(up.cdr_posts) == 1
    html = c.get("/eps-granskning").get_data(as_text=True)
    assert "Svaret är godkänt" in html and "inom tio minuter" in html


def test_a_refused_decision_tells_eps_nothing(c, up, eps):
    up.decision_response = _Resp(403, {"error": "forbidden"})
    _decide(c, R1, action="approve")
    assert eps["calls"] == []
