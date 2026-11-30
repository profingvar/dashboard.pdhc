"""#1065 on Postgres, through the real migration chain up to jrnl1065a:
the widened ck_jprov_kind, the narrowed ck_jprov_beslut_role, and the two
append-only inbox tables. Uses the cluster of test_journal_postgres_1064.py
(skipped, and says so, without Postgres 16 binaries). Synthetic data only."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text

from app.tests.journal_harness import PATIENT, UNIT_A
from app.tests.test_journal_postgres_1064 import (  # noqa: F401 - fixtures
    _app, _beslut, _fix_ref, _insert, _keep_logging, migrated, pg)


def _vardplan(**over):
    return _fix_ref(_beslut(**{"post_kind": "vardplan", "agent_role": "nurse", **over}))


@pytest.mark.parametrize("over", [{}, {"agent_role": "doctor"},
                                  {"activity": "signerad", "second_factor_method": "totp"}])
def test_postgres_accepts_a_care_plan_note_by_a_nurse_or_doctor(migrated, over):
    with migrated.begin() as c:
        _insert(c, _vardplan(**over))


@pytest.mark.parametrize("label,over", [
    ("care-plan kind on an Encounter", {"target_type": "Encounter"}),
    ("an SU creates a care-plan note", {"agent_role": "su_admin", "unit_guid": None}),
    ("unknown kind", {"post_kind": "annat"}),
])
def test_postgres_refuses_a_care_plan_note_breaking_the_rule(migrated, label, over):
    with migrated.connect() as c:
        with pytest.raises(Exception, match="(?i)check constraint"):
            with c.begin():
                _insert(c, _vardplan(**over))


def test_postgres_a_nurse_still_cannot_make_a_decision(migrated):
    with migrated.connect() as c:
        with pytest.raises(Exception, match="ck_jprov_beslut_role"):
            with c.begin():
                _insert(c, _fix_ref(_beslut(agent_role="nurse")))


def _recipient(c, **over):
    d = {"guid": str(uuid.uuid4()), "patient_guid": PATIENT, "post_type": "ClinicalImpression",
         "post_id": "p1", "post_version": 1, "post_ref": "ClinicalImpression/p1/_history/1",
         "care_unit_guid": UNIT_A, "role": "nurse", "sender_user_guid": "u1",
         "sender_role": "doctor", "sender_unit_guid": UNIT_A, "provenance_guid": "e1"}
    d.update(over)
    c.execute(text(f"INSERT INTO journal_recipient ({', '.join(d)}) "
                   f"VALUES ({', '.join(':' + k for k in d)})"), d)
    return d["guid"]


def test_postgres_the_inbox_tables_are_append_only(migrated):
    with migrated.begin() as c:
        g = _recipient(c)
        c.execute(text("INSERT INTO inbox_event (guid, user_guid, recipient_guid, post_ref, "
                       "patient_guid, event, care_unit_guid, role) VALUES (:e, 'n1', :g, "
                       "'ClinicalImpression/p1/_history/1', :p, 'read', :u, 'nurse')"),
                  {"e": str(uuid.uuid4()), "g": g, "p": PATIENT, "u": UNIT_A})
    for sql in ("UPDATE journal_recipient SET role='doctor'", "DELETE FROM journal_recipient",
                "TRUNCATE journal_recipient", "UPDATE inbox_event SET event='acknowledged'",
                "DELETE FROM inbox_event", "TRUNCATE inbox_event"):
        with migrated.connect() as c:
            with pytest.raises(Exception, match="append-only"):
                with c.begin():
                    c.execute(text(sql))


@pytest.mark.parametrize("over,match", [
    # since jrnl1065b the CHECK is a shape (C3), not the three seed roles
    ({"role": "Chef Läkare"}, "ck_jrcpt_role"),
    ({"role": "su_admin"}, "ck_jrcpt_role"),
    ({"role": ""}, "ck_jrcpt_role"),
    ({"care_unit_guid": "bbbbbbbb-0000-4000-8000-00000000000b"}, "ck_jrcpt_own_unit"),
    ({"post_ref": "ClinicalImpression/p1/_history/2"}, "ck_jrcpt_post_versioned"),
])
def test_postgres_refuses_a_malformed_address(migrated, over, match):
    with migrated.connect() as c:
        with pytest.raises(Exception, match=match):
            with c.begin():
                _recipient(c, **over)


def test_postgres_one_mark_per_person_post_and_event(migrated):
    row = {"user_guid": "n9", "post_ref": "ClinicalImpression/p9/_history/1"}
    sql = text("INSERT INTO inbox_event (guid, user_guid, recipient_guid, post_ref, patient_guid, "
               "event, care_unit_guid, role) VALUES (:e, :u, 'r', :ref, :p, 'acknowledged', "
               ":unit, 'nurse')")
    with migrated.begin() as c:
        c.execute(sql, {"e": str(uuid.uuid4()), "u": row["user_guid"], "ref": row["post_ref"],
                        "p": PATIENT, "unit": UNIT_A})
    with migrated.connect() as c:
        with pytest.raises(Exception, match="uq_inbox_once"):
            with c.begin():
                c.execute(sql, {"e": str(uuid.uuid4()), "u": row["user_guid"],
                                "ref": row["post_ref"], "p": PATIENT, "unit": UNIT_A})


def test_postgres_jrnl1065a_downgrades_only_without_care_plan_notes(pg):
    from flask_migrate import downgrade, upgrade
    url = pg("dash_1065_down")
    app = _app(url)
    eng = create_engine(url)
    with app.app_context():
        upgrade()
        downgrade(revision="jrnl1064a")                     # nothing held: allowed
    with eng.connect() as c:
        assert c.execute(text("SELECT to_regclass('journal_recipient')")).scalar() is None
        con = c.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                             "WHERE conname='ck_jprov_kind'")).scalar()
        assert "vardplan" not in con                         # the #1057 form is back
    with app.app_context():
        upgrade()
    with eng.begin() as c:
        _insert(c, _vardplan())
    with app.app_context():
        with pytest.raises(SystemExit):
            downgrade(revision="jrnl1064a")
    with eng.connect() as c:
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == "jrnl1065b"
    eng.dispose()


# ================================================================ jrnl1065b (C3, C7)

@pytest.mark.parametrize("role", ["physiotherapist", "underskoterska", "a" * 64])
def test_postgres_an_address_may_name_any_care_role_from_sso(migrated, role):
    """C3: a care role an SU adds in sso's register can be addressed; the
    pinned ('doctor','nurse','other_care') of jrnl1065a would refuse it."""
    with migrated.begin() as c:
        g = _recipient(c, role=role, post_ref=f"ClinicalImpression/{role[:8]}/_history/1",
                       post_id=role[:8])
        c.execute(text("INSERT INTO inbox_event (guid, user_guid, recipient_guid, post_ref, "
                       "patient_guid, event, care_unit_guid, role) VALUES (:e, 'f1', :g, "
                       ":ref, :p, 'read', :u, :r)"),
                  {"e": str(uuid.uuid4()), "g": g, "p": PATIENT, "u": UNIT_A, "r": role,
                   "ref": f"ClinicalImpression/{role[:8]}/_history/1"})


def test_postgres_a_role_longer_than_sso_codes_is_refused(migrated):
    with migrated.connect() as c:
        with pytest.raises(Exception, match="(?i)too long|ck_jrcpt_role"):
            with c.begin():
                _recipient(c, role="a" * 65)


def test_postgres_user_preference_is_a_plain_setting(migrated):
    with migrated.begin() as c:
        c.execute(text("INSERT INTO user_preference (user_guid, inbox_start) "
                       "VALUES ('f1', true)"))
        c.execute(text("UPDATE user_preference SET inbox_start = false WHERE user_guid='f1'"))
        assert c.execute(text("SELECT inbox_start FROM user_preference WHERE user_guid='f1'")
                         ).scalar() is False


def test_postgres_jrnl1065b_downgrades_only_without_new_roles(pg):
    from flask_migrate import downgrade, upgrade
    url = pg("dash_1065b_down")
    app = _app(url)
    eng = create_engine(url)
    with app.app_context():
        upgrade()
    with eng.begin() as c:
        _recipient(c)                                         # a seed role: no obstacle
    with app.app_context():
        downgrade(revision="jrnl1065a")
    with eng.connect() as c:
        con = c.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                             "WHERE conname='ck_jrcpt_role'")).scalar()
        assert "other_care" in con                            # the pinned form is back
        assert c.execute(text("SELECT to_regclass('user_preference')")).scalar() is None
    with app.app_context():
        upgrade()
    with eng.begin() as c:
        _recipient(c, role="physiotherapist", post_ref="ClinicalImpression/p2/_history/1",
                   post_id="p2")
    with app.app_context():
        with pytest.raises(SystemExit):
            downgrade(revision="jrnl1065a")
    with eng.connect() as c:
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == "jrnl1065b"
    eng.dispose()
