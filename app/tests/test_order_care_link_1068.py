"""#1068 — the "Beställ vård" URL builder (app/services/order_care_link.py)."""
from __future__ import annotations

import pytest
from flask import Flask

from app.services.order_care_link import order_care_url

P = "11111111-2222-4333-8444-555555555555"
U = "aaaaaaaa-0000-4000-8000-00000000000a"


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.delenv("REQUEST_BASE_URL", raising=False)
    app = Flask(__name__)

    def run(base, *a, **k):
        app.config["REQUEST_BASE_URL"] = base
        with app.app_context():
            return order_care_url(*a, **k)
    return run


def test_patient_and_unit(ctx):
    assert ctx("https://request.pdhc.se/", P, U) == (
        f"https://request.pdhc.se/service-requests/create?patient={P}&org={U}")


def test_patient_only_when_the_unit_is_unknown(ctx):
    assert ctx("https://request.pdhc.se", P) == (
        f"https://request.pdhc.se/service-requests/create?patient={P}")
    assert ctx("https://request.pdhc.se", P, "") == (
        f"https://request.pdhc.se/service-requests/create?patient={P}")


def test_guids_are_normalised_to_lower_case(ctx):
    assert ctx("https://r.test", P.upper(), U.upper()).endswith(f"patient={P}&org={U}")


def test_unset_base_gives_none_no_fabricated_default(ctx):
    assert ctx("", P, U) is None
    assert ctx("   ", P) is None


def test_the_environment_is_the_fallback_like_request_client(monkeypatch):
    monkeypatch.setenv("REQUEST_BASE_URL", "https://env.test")
    app = Flask(__name__)
    with app.app_context():
        assert order_care_url(P) == f"https://env.test/service-requests/create?patient={P}"


def test_a_non_http_base_gives_none(ctx):
    assert ctx("javascript:alert(1)", P) is None


@pytest.mark.parametrize("bad", ["19121212-1212", "191212121212", "not-a-guid", None,
                                 P + "x", "{" + P + "}", P.replace("-", "")])
def test_never_a_personnummer_or_other_non_guid_as_patient(ctx, bad):
    assert ctx("https://r.test", bad, U) is None


def test_a_bad_unit_is_dropped_not_passed_through(ctx):
    url = ctx("https://r.test", P, "x&patient=evil")
    assert url == f"https://r.test/service-requests/create?patient={P}"


# ---- #1068 wired into #1066's second row ---------------------------------

from app.tests.journal_harness import (  # noqa: E402,F401 - fixtures
    PATIENT, app, as_user, client, jwho, services)
from app.tests.test_journal_journal_1064 import doctor  # noqa: E402


def test_the_second_row_has_bestall_vard_with_only_the_patient(client, as_user):
    as_user(doctor())
    html = client.get(f"/dashboard/view/{PATIENT}").get_data(as_text=True)
    href = f"https://request.test/service-requests/create?patient={PATIENT}"
    assert f'href="{href}" id="order-care-nav"' in html
    assert ">Beställ vård</a>" in html


def test_no_request_base_url_no_bestall_vard(app, client, as_user, monkeypatch):
    app.config["REQUEST_BASE_URL"] = ""
    monkeypatch.delenv("REQUEST_BASE_URL", raising=False)
    as_user(doctor())
    html = client.get(f"/dashboard/view/{PATIENT}").get_data(as_text=True)
    assert 'id="order-care-nav"' not in html
