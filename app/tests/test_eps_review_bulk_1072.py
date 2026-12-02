"""#1072 bulk vidimering on "EPS att granska", and task answers shown readably.

Real routes with AUTH_MODE=sso (request loader, care-delivery gate, CSRF all
run). Only the HTTP boundary is patched: the fake of test_eps_review_1044,
extended with cdr1's `POST /api/v1/reviews/approve-batch` (all or nothing).
"""
from __future__ import annotations

import re

import pytest
import requests

from app.tests.test_eps_review_1044 import (  # noqa: F401  (fixture `app`)
    CDR, OUTSIDE, P1, P2, R1, R2, R3, R4, TOKEN, FakeUpstreams, _Resp,
    _audit_rows, _csrf, _items, _nurse, app,
)

TASK = "dddddddd-0000-4000-8000-0000000000aa"
TXN = "eeeeeeee-0000-4000-8000-0000000000bb"
URL = "/eps-granskning/godkann-markerade"


def _task_item():
    """A task answer as cdr1 lists it: no EPS section, link_id = the
    transaction GUID, the concept name as label, `display` in words."""
    return {"guid": TASK, "patient_guid": P2, "section": None, "link_id": TXN,
            "label": "Kroppsvikt", "value": 72.5, "unit": "kg",
            "display": "72.5 kg",
            "recorded_at": "2026-12-01T07:30:00+00:00",
            "submitted_at": "2026-12-01T07:31:00+00:00",
            "review_status": "pending", "can_decide": True}


class BatchFake(FakeUpstreams):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.batch_posts: list[dict] = []
        self.batch_response = None

    def post(self, url, headers=None, json=None, timeout=None, **kw):
        if url != f"{CDR}/api/v1/reviews/approve-batch":
            return super().post(url, headers=headers, json=json, timeout=timeout, **kw)
        headers = headers or {}
        self.batch_posts.append({"json": json, "headers": dict(headers)})
        refusal = self._credential_refusal(headers)
        if refusal:
            return refusal
        if isinstance(self.batch_response, Exception):
            raise self.batch_response
        if self.batch_response is not None:
            return self.batch_response
        known = {i["guid"] for i in self.items}
        refused = [{"guid": g, "reason": "forbidden"} for g in json["guids"]
                   if g not in known]
        refused += [{"guid": g, "reason": "already_decided"} for g in json["guids"]
                    if g in self.decided]
        if refused:   # all or nothing
            return _Resp(403 if any(r["reason"] == "forbidden" for r in refused)
                         else 409, {"error": "batch_refused", "refused": refused})
        for g in json["guids"]:
            self.decided[g] = "endorsed"
        return _Resp(200, {"batch_id": "batch-1", "approved": [
            {"guid": g, "endorsement_guid": f"end-{g[-4:]}"} for g in json["guids"]]})


@pytest.fixture
def up(monkeypatch):
    fake = BatchFake(items=_items() + [_task_item()])
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    return fake


@pytest.fixture
def c(app, up):
    client = app.test_client()
    with client.session_transaction() as s:
        s["sso_token"] = TOKEN
    return client


def _post(client, guids, **form):
    form.setdefault("csrf_token", _csrf(client))
    return client.post(URL, data=dict(form, guids=guids))


# --------------------------------------------------------------------------
# the page
# --------------------------------------------------------------------------

def test_each_decidable_item_has_an_UNTICKED_checkbox(c, up):
    html = c.get("/eps-granskning").get_data(as_text=True)
    boxes = re.findall(r'<input type="checkbox" class="rv-mark"[^>]*>', html)
    assert len(boxes) == 5
    assert all('form="rv-bulk"' in b and 'name="guids"' in b for b in boxes)
    assert not any("checked" in b for b in boxes), "something was pre-ticked"
    assert {re.search(r'value="([^"]+)"', b).group(1) for b in boxes} == \
        {R1, R2, R3, R4, TASK}
    assert 'id="rv-bulk"' in html and "Godkänn markerade" in html
    assert 'id="rv-bulk-all"' in html and "Markera alla" in html


def test_an_item_the_caller_may_not_decide_has_no_checkbox(c, up):
    up.items = [dict(i, can_decide=False) if i["guid"] == R1 else i
                for i in up.items]
    html = c.get("/eps-granskning").get_data(as_text=True)
    assert f'value="{R1}" form="rv-bulk"' not in html
    assert f'value="{R2}" form="rv-bulk"' in html


def test_no_decidable_item_no_bulk_form(c, up):
    up.items = [dict(i, can_decide=False) for i in up.items]
    html = c.get("/eps-granskning").get_data(as_text=True)
    assert 'id="rv-bulk"' not in html and 'class="rv-mark"' not in html


def test_card_rows_get_no_checkbox(c, up):
    up.items = [dict(_task_item(), card_version="11111111-0000-4000-8000-000000000001")]
    html = c.get("/eps-granskning").get_data(as_text=True)
    assert 'class="rv-mark"' not in html


def test_a_task_answer_is_shown_readably(c, up):
    html = c.get("/eps-granskning").get_data(as_text=True)
    m = re.search(rf'<div class="rv-item" data-review="{TASK}" data-task="1">(.*?)</div>\s*</div>',
                  html, re.S)
    assert m, "the task answer is not rendered as a task"
    block = html[m.start():m.start() + 4000]
    assert "Svar på uppgift från vården" in block
    assert "Kroppsvikt" in block
    assert "72.5 kg" in block and "kg kg" not in block
    assert "Avser 2026-12-01 08:30" in block
    assert TXN not in html, "a transaction GUID is shown as a name"


# --------------------------------------------------------------------------
# the POST
# --------------------------------------------------------------------------

def test_ticked_guids_are_posted_to_cdr_with_the_operators_bearer(app, c, up):
    r = _post(c, [R1, TASK, R1])
    assert r.status_code == 303
    (call,) = up.batch_posts
    assert call["json"] == {"guids": [R1, TASK]}            # deduplicated
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert "X-Service-Key" not in call["headers"]
    page = c.get("/eps-granskning").get_data(as_text=True)
    assert "2 svar är godkända" in page
    assert f'data-review="{R1}"' not in page and f'data-review="{R2}"' in page
    (row,) = [a for a in _audit_rows(app) if a["event"] == "eps_review_bulk_approve"]
    assert row["n"] == 2 and row["payload"]["outcome"] == "sent"
    assert row["payload"]["batch_id"] == "batch-1"
    assert "72.5" not in str(row["payload"])                # never the answer


def test_refusals_are_shown_in_swedish_and_nothing_is_approved(app, c, up):
    up.decided[R2] = "rejected"
    r = _post(c, [R1, R2])
    assert r.status_code == 303
    page = c.get("/eps-granskning").get_data(as_text=True)
    assert "Inget av de markerade svaren godkändes" in page
    assert "är redan beslutat av någon annan" in page
    assert up.decided.get(R1) is None
    (row,) = [a for a in _audit_rows(app) if a["event"] == "eps_review_bulk_approve"]
    assert row["payload"]["outcome"] == "refused"
    assert row["payload"]["refused"] == [{"guid": R2, "reason": "already_decided"}]


def test_a_foreign_guid_refusal_is_named(c, up):
    ghost = "ffffffff-0000-4000-8000-000000000009"
    _post(c, [R1, ghost])
    page = c.get("/eps-granskning").get_data(as_text=True)
    assert "finns inte inom dina vårdenheter" in page
    assert up.decided == {}


def test_nothing_ticked_sends_nothing(c, up):
    r = _post(c, [])
    assert r.status_code == 303 and up.batch_posts == []
    assert "Inga svar är markerade" in c.get("/eps-granskning").get_data(as_text=True)


def test_a_non_guid_is_stopped_before_cdr(c, up):
    _post(c, [R1, "../../etc"])
    assert up.batch_posts == []


def test_more_than_200_is_stopped_before_cdr(c, up):
    guids = ["%08x-0000-4000-8000-000000000000" % i for i in range(201)]
    _post(c, guids)
    assert up.batch_posts == []


def test_an_unanswered_batch_is_reported_as_unknown(c, up):
    up.batch_response = requests.Timeout("slow")
    r = _post(c, [R1])
    assert r.status_code == 502 and "OKÄNT" in r.get_data(as_text=True)


@pytest.mark.parametrize("token", [None, "wrong"])
def test_csrf_is_required(c, up, token):
    form = {"guids": [R1]}
    if token:
        form["csrf_token"] = token
    r = c.post(URL, data=form)
    assert r.status_code == 403 and up.batch_posts == []


@pytest.mark.parametrize("who", sorted(OUTSIDE))
def test_a_user_outside_the_gate_is_refused(c, up, who):
    up.blob = OUTSIDE[who]
    r = c.post(URL, data={"guids": [R1]})
    assert r.status_code == 403
    assert up.batch_posts == [] and up.cdr_gets == []


def test_a_task_answer_without_a_label_never_shows_its_transaction_guid(c, up):
    up.items = [dict(_task_item(), label=None, display=None)]
    html = c.get("/eps-granskning").get_data(as_text=True)
    assert "Uppgift utan namn" in html and "72.5 kg" in html
    assert TXN not in html


def test_an_older_cdr_without_the_route_is_named(c, up):
    from app.tests.test_eps_review_1044 import _HTML_404
    up.batch_response = _HTML_404
    r = _post(c, [R1])
    assert r.status_code == 502
    assert "CDR saknar gruppgodkännande" in r.get_data(as_text=True)
