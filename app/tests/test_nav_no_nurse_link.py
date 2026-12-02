"""2026-12-02: the top bar has no "Dashboard" link to /nurse (403 for a doctor)."""
import os


def test_base_template_has_no_nurse_link():
    p = os.path.join(os.path.dirname(__file__), "..", "templates", "base.html")
    html = open(p, encoding="utf-8").read()
    assert 'href="/nurse"' not in html
    assert ">Dashboard</a>" not in html


def test_the_top_row_is_in_swedish():
    """Operator 2026-12-02: "choose patient" -> "Välj patient" (and Logga ut)."""
    p = os.path.join(os.path.dirname(__file__), "..", "templates", "base.html")
    html = open(p, encoding="utf-8").read()
    assert ">Välj patient</a>" in html and ">Logga ut</a>" in html
    assert "choose patient" not in html and ">Logout</a>" not in html
