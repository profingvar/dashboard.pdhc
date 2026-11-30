"""The journal's guarantees IN POSTGRES, through dashboard's real migrations
(#1064; ported from record.pdhc/tests/test_journal_postgres.py).

Starts a throw-away Postgres 16 cluster (initdb in a temp dir, a free port on
127.0.0.1, removed afterwards), runs `flask db upgrade` — dashboard's whole
chain up to jrnl1064a — and then tries to rewrite history with raw SQL.
Skipped, and says so, when no Postgres binaries are found: set
DASHBOARD_TEST_PG_BIN to the directory holding initdb and pg_ctl, or install
postgresql@16 with Homebrew.

Beyond record's version: dashboard_audit and journal_cutover are append-only
too (B6), and jrnl1064a's downgrade runs only while the journal is empty.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import uuid

import pytest
from sqlalchemy import create_engine, text

from app.tests.journal_harness import PATIENT, UNIT_A

CANDIDATES = [os.environ.get("DASHBOARD_TEST_PG_BIN") or "",
              "/opt/homebrew/opt/postgresql@16/bin", "/usr/local/opt/postgresql@16/bin",
              "/usr/lib/postgresql/16/bin"]


def _pg_bin():
    for d in CANDIDATES:
        if d and os.path.isfile(os.path.join(d, "initdb")) and \
                os.path.isfile(os.path.join(d, "pg_ctl")):
            return d
    return None


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="module")
def pg():
    """A cluster; yields newdb(name) -> SQLAlchemy URL of a fresh database."""
    bindir = _pg_bin()
    if not bindir:
        pytest.skip("no Postgres 16 binaries (initdb, pg_ctl) found; set DASHBOARD_TEST_PG_BIN")
    tmp = tempfile.mkdtemp(prefix="dashboard_pg_")
    data, port = os.path.join(tmp, "data"), _free_port()
    subprocess.run([f"{bindir}/initdb", "-D", data, "-U", "dash", "--auth=trust", "-E", "UTF8"],
                   check=True, capture_output=True)
    subprocess.run([f"{bindir}/pg_ctl", "-D", data, "-l", os.path.join(tmp, "log"), "-w",
                    "-o", f"-p {port} -k {tmp} -c listen_addresses=127.0.0.1", "start"],
                   check=True, capture_output=True)

    def newdb(name):
        subprocess.run([f"{bindir}/createdb", "-h", "127.0.0.1", "-p", str(port), "-U", "dash",
                        name], check=True, capture_output=True)
        return f"postgresql+psycopg2://dash@127.0.0.1:{port}/{name}"
    try:
        yield newdb
    finally:
        subprocess.run([f"{bindir}/pg_ctl", "-D", data, "-m", "immediate", "stop"],
                       capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(scope="module", autouse=True)
def _keep_logging():
    """flask_migrate's upgrade() runs alembic's fileConfig, which DISABLES every
    logger that already exists — and later tests that assert on a log line
    (test_sparr_unconfigured.py) then see nothing. Restore what was enabled."""
    import logging
    before = {n: lg.disabled for n, lg in logging.Logger.manager.loggerDict.items()
              if isinstance(lg, logging.Logger)}
    root_level = logging.getLogger().level
    yield
    for n, lg in logging.Logger.manager.loggerDict.items():
        if isinstance(lg, logging.Logger):
            lg.disabled = before.get(n, False)
    logging.getLogger().setLevel(root_level)


def _app(url):
    from app import create_app
    return create_app({"TESTING": True, "AUTH_MODE": "off", "SECRET_KEY": "t",
                       "DATABASE_URL": url})


@pytest.fixture(scope="module")
def migrated(pg):
    from flask_migrate import upgrade
    url = pg("dash_test")
    with _app(url).app_context():
        upgrade()
    eng = create_engine(url)
    yield eng
    eng.dispose()


def _row(**over):
    d = {"guid": str(uuid.uuid4()), "activity": "signerad", "target_type": "Encounter",
         "target_id": "e1", "target_version": 1, "target_ref": "Encounter/e1/_history/1",
         "patient_guid": PATIENT, "agent_user_guid": "u1", "agent_role": "doctor",
         "unit_guid": UNIT_A, "second_factor_method": "passkey", "reason": None}
    d.update(over)
    return d


def _insert(conn, d):
    conn.execute(text(f"INSERT INTO journal_provenance ({', '.join(d)}) "
                      f"VALUES ({', '.join(':' + k for k in d)})"), d)


def test_migrations_reach_head_on_postgres(migrated):
    with migrated.connect() as c:
        # #1065: jrnl1065b (address roles from sso, the start-page choice) is the head now
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == "jrnl1065b"


@pytest.mark.parametrize("sql", [
    "UPDATE journal_provenance SET agent_user_guid='someone-else'",
    "DELETE FROM journal_provenance",
    "TRUNCATE journal_provenance",
    # empty here, so only the statement trigger can fire on them (a row
    # trigger on zero rows proves nothing) — the row triggers are tested below
    "TRUNCATE journal_cutover",
    "TRUNCATE dashboard_audit"])
def test_postgres_refuses_to_change_history(migrated, sql):
    with migrated.begin() as c:
        _insert(c, _row(agent_user_guid=f"u-{uuid.uuid4()}"))
    with migrated.connect() as c:
        before = c.execute(text("SELECT count(*) FROM journal_provenance")).scalar()
    with migrated.connect() as c:
        with pytest.raises(Exception, match="append-only"):
            with c.begin():
                c.execute(text(sql))
    with migrated.connect() as c:
        assert c.execute(text("SELECT count(*) FROM journal_provenance")).scalar() == before
        assert c.execute(text(
            "SELECT count(*) FROM journal_provenance WHERE agent_user_guid='someone-else'"
        )).scalar() == 0


@pytest.mark.parametrize("over,match", [
    ({"target_ref": "Encounter/e1"}, "ck_jprov_target_versioned"),
    ({"activity": "rattad", "reason": None}, "ck_jprov_reason"),
    ({"activity": "makulerad", "reason": "  "}, "ck_jprov_reason"),
    ({"second_factor_method": None}, "ck_jprov_second_factor"),
    ({"activity": "raderad"}, "ck_jprov_activity"),
    ({"agent_role": "other"}, "ck_jprov_role"),
    ({"agent_role": "su_admin", "unit_guid": None}, "ck_jprov_su_actions"),   # SU signing
    ({"activity": "makulerad", "reason": "r", "unit_guid": None}, "ck_jprov_unit"),
])
def test_postgres_refuses_a_malformed_event(migrated, over, match):
    with migrated.connect() as c:
        tx = c.begin()
        with pytest.raises(Exception, match=match):
            _insert(c, _row(**over, agent_user_guid=f"u-{uuid.uuid4()}"))
        tx.rollback()


@pytest.mark.parametrize("activity", ["rattad", "makulerad", "felregistrerad"])
def test_postgres_accepts_su_admin_on_the_author_or_su_activities(migrated, activity):
    with migrated.begin() as c:
        _insert(c, _row(activity=activity, reason="r", agent_role="su_admin", unit_guid=None,
                        agent_user_guid=f"su-{uuid.uuid4()}"))


def test_postgres_refuses_a_double_signature(migrated):
    who = f"u-{uuid.uuid4()}"
    with migrated.begin() as c:
        _insert(c, _row(agent_user_guid=who, target_ref="Encounter/e9/_history/1",
                        target_id="e9"))
    with migrated.connect() as c:
        tx = c.begin()
        with pytest.raises(Exception, match="uq_jprov_once_per_person"):
            _insert(c, _row(agent_user_guid=who, target_ref="Encounter/e9/_history/1",
                            target_id="e9"))
        tx.rollback()


def test_server_sets_recorded_at_by_default(migrated):
    with migrated.begin() as c:
        g = str(uuid.uuid4())
        _insert(c, _row(guid=g, agent_user_guid=f"u-{uuid.uuid4()}"))
        assert c.execute(text("SELECT recorded_at IS NOT NULL FROM journal_provenance "
                              "WHERE guid=:g"), {"g": g}).scalar() is True


# ================================================================ journal_task (#1056, rec0003)

def _task(conn, **over):
    oid = str(uuid.uuid4())
    d = {"guid": str(uuid.uuid4()), "status": "requested", "focus_id": oid, "focus_version": 1,
         "focus_ref": f"Observation/{oid}/_history/1", "observation_status": "final",
         "patient_guid": PATIENT, "owner_user_guid": "u-orderer", "unit_guid": UNIT_A,
         "priority": "urgent", "limit_state": "pending",
         "snapshot": '{"term": "P-Glukos", "value": 12.4}'}
    d.update(over)
    cols = ", ".join(d)
    vals = ", ".join(f"CAST(:{k} AS JSONB)" if k == "snapshot" else f":{k}" for k in d)
    conn.execute(text(f"INSERT INTO journal_task ({cols}) VALUES ({vals})"), d)
    return d["guid"]


def _complete(c, g):
    c.execute(text("UPDATE journal_task SET status='completed', completed_at=now(), "
                   "completed_by_user_guid='u1', vidimering_event_guid=:e WHERE guid=:g"),
              {"g": g, "e": str(uuid.uuid4())})


def test_postgres_open_task_takes_its_verdict_and_completes_once(migrated):
    with migrated.begin() as c:
        g = _task(c)
        c.execute(text("UPDATE journal_task SET priority='routine', limit_state='judged', "
                       "limit_basis=CAST('{\"status\": \"inside\"}' AS JSONB) WHERE guid=:g"),
                  {"g": g})
        _complete(c, g)
        assert c.execute(text("SELECT status FROM journal_task WHERE guid=:g"),
                         {"g": g}).scalar() == "completed"


@pytest.mark.parametrize("sql", [
    "UPDATE journal_task SET status='requested', completed_at=NULL, "
    "completed_by_user_guid=NULL, vidimering_event_guid=NULL WHERE guid=:g",
    "UPDATE journal_task SET completed_by_user_guid='someone-else' WHERE guid=:g",
    "UPDATE journal_task SET priority='routine' WHERE guid=:g",
    "DELETE FROM journal_task WHERE guid=:g",
    "TRUNCATE journal_task",
])
def test_postgres_a_completed_task_cannot_change(migrated, sql):
    with migrated.begin() as c:
        g = _task(c)
        _complete(c, g)
    with migrated.connect() as c:
        with pytest.raises(Exception, match="guarded"):
            with c.begin():
                c.execute(text(sql), {"g": g})
    with migrated.connect() as c:
        assert c.execute(text("SELECT status || completed_by_user_guid FROM journal_task "
                              "WHERE guid=:g"), {"g": g}).scalar() == "completedu1"


@pytest.mark.parametrize("sql", [
    "UPDATE journal_task SET owner_user_guid='someone-else' WHERE guid=:g",
    "UPDATE journal_task SET snapshot=CAST('{\"value\": 1}' AS JSONB) WHERE guid=:g",
    "UPDATE journal_task SET unit_guid=NULL WHERE guid=:g",
    "DELETE FROM journal_task WHERE guid=:g",
])
def test_postgres_an_open_task_keeps_its_identity(migrated, sql):
    with migrated.begin() as c:
        g = _task(c)
    with migrated.connect() as c:
        with pytest.raises(Exception, match="guarded"):
            with c.begin():
                c.execute(text(sql), {"g": g})


@pytest.mark.parametrize("over,match", [
    ({"focus_ref": "Observation/x"}, "ck_jtask_focus_versioned"),
    ({"observation_status": "preliminary"}, "ck_jtask_obs_status"),
    ({"status": "completed"}, "ck_jtask_completed"),
    ({"status": "cancelled"}, "ck_jtask_cancelled"),
    ({"priority": "stat"}, "ck_jtask_priority"),
])
def test_postgres_refuses_a_malformed_task(migrated, over, match):
    with migrated.connect() as c:
        tx = c.begin()
        with pytest.raises(Exception, match=match):
            _task(c, **over)
        tx.rollback()


def test_postgres_one_task_per_result_version(migrated):
    with migrated.begin() as c:
        g = _task(c)
        ref = c.execute(text("SELECT focus_ref FROM journal_task WHERE guid=:g"),
                        {"g": g}).scalar()
    oid = ref.split("/")[1]
    with migrated.connect() as c:
        tx = c.begin()
        with pytest.raises(Exception, match="uq_jtask_one_per_version"):
            _task(c, focus_id=oid, focus_ref=ref)
        tx.rollback()


@pytest.mark.parametrize("over", [
    {"activity": "vidimerad"},                                            # no task
    {"activity": "vidimerad", "based_on_task_guid": "t1"},                # not an Observation
])
def test_postgres_a_vidimering_names_its_task_and_an_observation(migrated, over):
    with migrated.connect() as c:
        tx = c.begin()
        with pytest.raises(Exception, match="ck_jprov_vidimerad"):
            _insert(c, _row(**over, agent_user_guid=f"u-{uuid.uuid4()}"))
        tx.rollback()


def test_postgres_accepts_a_vidimering_of_an_observation_version(migrated):
    with migrated.begin() as c:
        _insert(c, _row(activity="vidimerad", target_type="Observation", target_id="o1",
                        target_ref="Observation/o1/_history/1", based_on_task_guid="t1",
                        agent_user_guid=f"u-{uuid.uuid4()}"))


# ---------------------------------------------------------------- #1057 decisions (rec0004beslut)

def _beslut(**over):
    return _row(**{"activity": "skapad", "target_type": "ClinicalImpression",
                   "target_id": str(uuid.uuid4()), "second_factor_method": None,
                   "agent_user_guid": f"u-{uuid.uuid4()}", "post_kind": "beslut", **over})


def _fix_ref(d):
    d["target_ref"] = f"{d['target_type']}/{d['target_id']}/_history/{d['target_version']}"
    return d


@pytest.mark.parametrize("label,over", [
    ("a nurse creates a decision", {"agent_role": "nurse"}),
    ("a nurse signs a decision", {"agent_role": "nurse", "activity": "signerad",
                                  "second_factor_method": "totp"}),
    ("decision kind on an Encounter", {"target_type": "Encounter"}),
    ("unknown kind", {"post_kind": "annat"}),
    # the COALESCE in ck_jprov_su_actions: post_kind NULL must not read as allowed
    ("an SU signs a plain note", {"agent_role": "su_admin", "unit_guid": None,
                                  "activity": "signerad", "second_factor_method": "passkey",
                                  "post_kind": None}),
    ("an SU countersigns a decision", {"agent_role": "su_admin", "unit_guid": None,
                                       "activity": "kontrasignerad",
                                       "second_factor_method": "passkey"}),
])
def test_postgres_refuses_a_decision_event_breaking_the_rule(migrated, label, over):
    with migrated.connect() as c:
        with pytest.raises(Exception, match="(?i)check constraint"):
            with c.begin():
                _insert(c, _fix_ref(_beslut(**over)))


@pytest.mark.parametrize("over", [
    {}, {"agent_role": "su_admin", "unit_guid": None},
    {"agent_role": "su_admin", "unit_guid": UNIT_A, "activity": "signerad",
     "second_factor_method": "passkey"},
    {"post_kind": None, "agent_role": "nurse"},
])
def test_postgres_accepts_a_decision_event_by_the_rule(migrated, over):
    with migrated.begin() as c:
        _insert(c, _fix_ref(_beslut(**over)))


# ================================================================ #1064: B6 and the cutover row

def _audit(conn):
    g = str(uuid.uuid4())
    conn.execute(text("INSERT INTO dashboard_audit (guid, timestamp, user_org_guids, route, "
                      "response_status, event_type) VALUES (:g, now(), CAST('[]' AS JSONB), "
                      "'GET /journal/patient/<patient_guid>', 200, 'journal_read')"), {"g": g})
    return g


@pytest.mark.parametrize("sql", [
    "UPDATE dashboard_audit SET response_status=500 WHERE guid=:g",
    "DELETE FROM dashboard_audit WHERE guid=:g",
    "TRUNCATE dashboard_audit"])
def test_postgres_dashboard_audit_is_append_only(migrated, sql):
    with migrated.begin() as c:
        g = _audit(c)
    with migrated.connect() as c:
        with pytest.raises(Exception, match="append-only"):
            with c.begin():
                c.execute(text(sql), {"g": g})
    with migrated.connect() as c:
        assert c.execute(text("SELECT response_status FROM dashboard_audit WHERE guid=:g"),
                         {"g": g}).scalar() == 200


def test_postgres_the_cutover_row_cannot_be_removed(migrated):
    with migrated.begin() as c:
        c.execute(text("INSERT INTO journal_cutover (guid, source_service, counts, digests) "
                       "VALUES (:g, 'record.pdhc', CAST('{}' AS JSONB), CAST('{}' AS JSONB))"),
                  {"g": str(uuid.uuid4())})
    for sql in ("DELETE FROM journal_cutover", "UPDATE journal_cutover SET imported_by='x'"):
        with migrated.connect() as c:
            with pytest.raises(Exception, match="append-only"):
                with c.begin():
                    c.execute(text(sql))


def test_postgres_downgrade_runs_only_while_the_journal_is_empty(pg):
    """jrnl1064a is reversible before data exists and refuses afterwards."""
    from flask_migrate import downgrade, upgrade
    url = pg("dash_downgrade")
    app = _app(url)
    eng = create_engine(url)
    with app.app_context():
        upgrade()
        downgrade(revision="drop0719cache01")             # empty: allowed
    with eng.connect() as c:
        assert c.execute(text("SELECT to_regclass('journal_provenance')")).scalar() is None
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == \
            "drop0719cache01"
        # dashboard_audit's trigger went with it: the table is as before
        assert c.execute(text("SELECT count(*) FROM pg_trigger WHERE tgrelid = "
                              "'dashboard_audit'::regclass AND NOT tgisinternal")).scalar() == 0
    with app.app_context():
        upgrade()
    with eng.begin() as c:
        _insert(c, _row(agent_user_guid="u-held"))
    with app.app_context():
        # flask_migrate logs the RuntimeError and exits 1
        with pytest.raises(SystemExit):
            downgrade(revision="drop0719cache01")
    with eng.connect() as c:
        assert c.execute(text("SELECT count(*) FROM journal_provenance")).scalar() == 1
        # the refused downgrade rolled back as a whole: still at the head
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == "jrnl1065b"
    eng.dispose()


# ================================================================ #1064 step 4 on Postgres

def test_postgres_round_trip_keeps_one_instant_across_an_offset(pg, tmp_path):
    """record (Postgres) -> file -> dashboard (Postgres), through both migration
    chains' tables: a time written as +01:00 is the same instant afterwards,
    JSONB survives, and the database digest equals the file's."""
    from datetime import timedelta, timezone

    from flask_migrate import upgrade

    from app import journal_transfer as jt
    from app.journal import transfer
    from app.tests import journal_transfer_seed as seed

    src_url, dst_url = pg("dash_src"), pg("dash_dst")
    src, dst = _app(src_url), _app(dst_url)
    plus1 = timezone(timedelta(hours=1))
    rows = seed.rows()
    for r in rows["journal_provenance"]:
        r["recorded_at"] = r["recorded_at"].astimezone(plus1)
    with src.app_context():
        upgrade()
        from app.models import db
        with db.engine.begin() as conn:
            for name in jt.TABLE_NAMES:
                for r in rows[name]:
                    conn.execute(transfer._tables()[name].insert().values(**r))
        with db.engine.connect() as conn:
            lines = jt.export_lines(conn, transfer._tables(), source_service="record.pdhc",
                                    generated_at="2026-11-27T20:00:00.000000Z")
    f = tmp_path / "pg.jsonl"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert '"recorded_at": "2026-11-25T08:00:00.123456Z"' in f.read_text()
    with dst.app_context():
        upgrade()
        transfer.run_import(str(f), apply=True, expect="3,2,1", echo=lambda *a: None)
        from app.models import db
        with db.engine.connect() as conn:
            d = jt.table_digests(conn, transfer._tables())
            cut = conn.execute(text("SELECT counts FROM journal_cutover")).scalar()
        header = __import__("json").loads(lines[0])
        assert {n: d[n]["digest"] for n in jt.TABLE_NAMES} == \
            {n: header["tables"][n]["digest"] for n in jt.TABLE_NAMES}
        assert cut == {"journal_provenance": 3, "journal_task": 2, "vidimering_cursor": 1}
