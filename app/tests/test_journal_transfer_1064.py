"""#1064 step 4: `flask journal-import` (and the shared transfer module).

The file is made by app/journal_transfer.export_lines from a SOURCE database
holding the seed (app/tests/journal_transfer_seed.py), exactly as record's
`flask journal-export` makes it; one test runs record.pdhc's real CLI in its
own venv for the cross-repo round trip. Postgres round trips are in
test_journal_postgres_1064.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy

from app import journal_transfer as jt
from app.journal import transfer
from app.tests import journal_transfer_seed as seed

#: sha256 of app/journal_transfer.py. The SAME constant is pinned in
#: record.pdhc/tests/test_journal_export_1064.py: change the file in one repo,
#: copy it to the other, update both pins.
TRANSFER_SHA256 = "03167eadb4fb72abe934d508967ad0528274361702a604fc3a212ee2e946559f"

HERE = os.path.dirname(os.path.abspath(__file__))
RECORD = os.path.abspath(os.path.join(HERE, "..", "..", "..", "record.pdhc"))


def _app():
    from app import create_app
    from app.models import db
    a = create_app({"TESTING": True, "SECRET_KEY": "t", "AUTH_MODE": "off",
                    "DATABASE_URL": "sqlite:///:memory:",
                    "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                    "SQLALCHEMY_ENGINE_OPTIONS": {
                        "connect_args": {"check_same_thread": False},
                        "poolclass": sqlalchemy.pool.StaticPool}})
    with a.app_context():
        db.create_all()
    return a


def _export(tmp_path, mutate=None, name="export.jsonl") -> str:
    """A source database with the seed -> the transfer file (record's shape)."""
    from app.models import db
    src = _app()
    with src.app_context():
        with db.engine.begin() as conn:
            seed.seed(conn, transfer._tables())
        with db.engine.connect() as conn:
            lines = jt.export_lines(conn, transfer._tables(), source_service="record.pdhc",
                                    generated_at="2026-11-27T20:00:00.000000Z")
    if mutate:
        lines = mutate(lines)
    p = tmp_path / name
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(p)


@pytest.fixture
def dst():
    a = _app()
    with a.app_context():
        yield a


def _counts():
    from app.journal.models import JournalCutover, JournalEvent, JournalTask, VidimeringCursor
    return (JournalEvent.query.count(), JournalTask.query.count(),
            VidimeringCursor.query.count(), JournalCutover.query.count())


def _quiet(*_a, **_k):
    return None


# ================================================================ the shared module

def test_the_transfer_module_is_pinned_byte_for_byte():
    path = os.path.join(HERE, "..", "journal_transfer.py")
    assert hashlib.sha256(open(path, "rb").read()).hexdigest() == TRANSFER_SHA256


def test_record_holds_the_same_bytes():
    other = os.path.join(RECORD, "app", "journal_transfer.py")
    if not os.path.exists(other):
        pytest.skip("record.pdhc is not checked out next to dashboard.pdhc")
    assert hashlib.sha256(open(other, "rb").read()).hexdigest() == TRANSFER_SHA256


def test_a_time_is_one_instant_whatever_its_offset():
    plus1 = datetime(2026, 11, 25, 9, 0, 0, 5, tzinfo=timezone(timedelta(hours=1)))
    naive_utc = datetime(2026, 11, 25, 8, 0, 0, 5)
    assert jt.canonical_value(plus1) == jt.canonical_value(naive_utc) == \
        "2026-11-25T08:00:00.000005Z"


def test_json_is_canonical_whatever_its_key_order():
    assert jt.canonical_value({"b": 1, "a": "å"}) == jt.canonical_value({"a": "å", "b": 1}) == \
        '{"a":"å","b":1}'


# ================================================================ dry run

def test_the_dry_run_tries_every_row_and_keeps_none(tmp_path, dst):
    f = _export(tmp_path)
    out = transfer.run_import(f, apply=False, expect=None, echo=_quiet)
    assert out["applied"] is False
    assert {n: r["inserted"] for n, r in out["result"].items()} == {
        "journal_provenance": 3, "journal_task": 2, "vidimering_cursor": 1}
    assert _counts() == (0, 0, 0, 0)
    from app.journal.access import journal_active
    assert journal_active() is False


# ================================================================ apply

def test_apply_moves_every_row_with_equal_digests_and_writes_the_cutover_last(tmp_path, dst):
    f = _export(tmp_path)
    header = json.loads(open(f).readline())
    transfer.run_import(f, apply=True, expect="3,2,1", imported_by="op", echo=_quiet)
    assert _counts() == (3, 2, 1, 1)
    from app.journal.models import JournalCutover, JournalEvent, JournalTask, VidimeringCursor, db
    with db.engine.connect() as conn:
        d = jt.table_digests(conn, transfer._tables())
    for n in jt.TABLE_NAMES:
        assert d[n]["digest"] == header["tables"][n]["digest"]
    cut = JournalCutover.query.one()
    assert cut.counts == {"journal_provenance": 3, "journal_task": 2, "vidimering_cursor": 1}
    assert cut.digests == {n: header["tables"][n]["digest"] for n in jt.TABLE_NAMES}
    assert cut.source_service == "record.pdhc" and cut.imported_by == "op"
    # nothing was re-stamped by a default: the recorded times and guids are the source's
    ev = db.session.get(JournalEvent, seed.EV_CREATE)
    assert jt.canonical_value(ev.recorded_at) == "2026-11-25T08:00:00.123456Z"
    t = db.session.get(JournalTask, seed.TASK_DONE)
    assert t.snapshot["å"] == "ä" and t.vidimering_event_guid == seed.EV_VIDIM
    # the cursor moves with the rows, so the sync resumes where record stopped
    assert db.session.get(VidimeringCursor, "cdr1").seq == 8
    from app.journal.access import journal_active
    assert journal_active() is True


def test_a_second_apply_skips_everything_and_writes_no_second_cutover(tmp_path, dst):
    f = _export(tmp_path)
    transfer.run_import(f, apply=True, expect="3,2,1", echo=_quiet)
    out = transfer.run_import(f, apply=True, expect="3,2,1", echo=_quiet)
    assert all(r["inserted"] == 0 for r in out["result"].values())
    assert out["cutover_existed"] is True and _counts() == (3, 2, 1, 1)


def test_the_cli_imports_through_click(tmp_path, dst):
    f = _export(tmp_path)
    r = dst.test_cli_runner().invoke(args=["journal-import", f, "--apply", "--expect", "3,2,1"])
    assert r.exit_code == 0, r.output
    assert "cutover written" in r.output and _counts() == (3, 2, 1, 1)
    r = dst.test_cli_runner().invoke(args=["journal-digest"])
    assert "journal_provenance: 3 rows" in r.output


# ================================================================ refusals: nothing, and no cutover

def test_apply_needs_expect(tmp_path, dst):
    with pytest.raises(jt.TransferError, match="--expect"):
        transfer.run_import(_export(tmp_path), apply=True, expect=None, echo=_quiet)
    assert _counts() == (0, 0, 0, 0)


@pytest.mark.parametrize("expect", ["3,2,0", "2,2,1", "3,2", "x,y,z"])
def test_a_wrong_expect_imports_nothing(tmp_path, dst, expect):
    with pytest.raises(jt.TransferError):
        transfer.run_import(_export(tmp_path), apply=True, expect=expect, echo=_quiet)
    assert _counts() == (0, 0, 0, 0)


def test_one_changed_byte_is_refused(tmp_path, dst):
    def flip(lines):
        out = list(lines)
        i = next(k for k, ln in enumerate(out) if seed.EV_SIGN in ln)
        out[i] = out[i].replace('"signerad"', '"skapad"', 1)
        return out
    with pytest.raises(jt.TransferError, match="digest"):
        transfer.run_import(_export(tmp_path, flip), apply=True, expect="3,2,1", echo=_quiet)
    assert _counts() == (0, 0, 0, 0)


def test_a_header_count_that_lies_is_refused(tmp_path, dst):
    def drop(lines):
        return [ln for ln in lines if seed.TASK_OPEN not in ln]
    with pytest.raises(jt.TransferError, match="header says 2 rows"):
        transfer.run_import(_export(tmp_path, drop), apply=True, expect="3,2,1", echo=_quiet)
    assert _counts() == (0, 0, 0, 0)


def test_a_guid_already_here_with_other_content_aborts_everything(tmp_path, dst):
    from app.journal.models import db
    clash = dict(seed.rows()["journal_provenance"][0], agent_display="Någon annan")
    with db.engine.begin() as conn:
        conn.execute(transfer._tables()["journal_provenance"].insert().values(**clash))
    with pytest.raises(jt.TransferError, match="already exists with other content"):
        transfer.run_import(_export(tmp_path), apply=True, expect="3,2,1", echo=_quiet)
    assert _counts() == (1, 0, 0, 0)                  # only the clashing row, as before


def test_a_row_here_that_the_file_lacks_aborts_on_the_database_digest(tmp_path, dst):
    from app.journal.models import db
    extra = dict(seed.rows()["journal_provenance"][0],
                 guid="f0000000-0000-4000-8000-0000000000ff", agent_user_guid="someone")
    with db.engine.begin() as conn:
        conn.execute(transfer._tables()["journal_provenance"].insert().values(**extra))
    with pytest.raises(jt.TransferError, match="after import the database holds 4"):
        transfer.run_import(_export(tmp_path), apply=True, expect="3,2,1", echo=_quiet)
    assert _counts() == (1, 0, 0, 0)


def test_a_file_with_an_unknown_column_is_refused(tmp_path, dst):
    def add(lines):
        out = list(lines)
        rec = json.loads(out[1])
        rec["row"]["extra"] = 1
        out[1] = json.dumps(rec)
        return out
    with pytest.raises(jt.TransferError, match="columns differ"):
        transfer.run_import(_export(tmp_path, add), apply=False, expect=None, echo=_quiet)


# ================================================================ the cross-repo round trip

def test_round_trip_from_records_real_export_cli(tmp_path, dst):
    """record.pdhc's `journal-export`, run in record's own venv on a SQLite file
    holding the seed, imported here: the digests agree across the two repos."""
    py = os.path.join(RECORD, "app", ".venv", "bin", "python")
    if not os.path.exists(py):
        pytest.skip("record.pdhc and its venv are not next to dashboard.pdhc")
    out = tmp_path / "from_record.jsonl"
    script = f"""
import runpy, sys
sys.path.insert(0, {RECORD!r})
from app import create_app
from app.models import db
seed = runpy.run_path({os.path.join(HERE, "journal_transfer_seed.py")!r})
app = create_app({{"TESTING": True, "AUTH_MODE": "off", "SECRET_KEY": "t",
                  "DATABASE_URL": "sqlite:///{tmp_path / 'record.db'}"}})
with app.app_context():
    db.create_all()
    from app.journal_export import _tables
    with db.engine.begin() as conn:
        seed["seed"](conn, _tables())
r = app.test_cli_runner().invoke(args=["journal-export", "--out", {str(out)!r}])
print(r.output)
sys.exit(r.exit_code)
"""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DATABASE_URL", "FLASK_"))}
    p = subprocess.run([py, "-c", script], cwd=RECORD, capture_output=True, text=True, env=env,
                       timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "expect: 3,2,1" in p.stdout
    assert oct(os.stat(out).st_mode & 0o777) == "0o600"
    header = json.loads(open(out).readline())
    transfer.run_import(str(out), apply=True, expect="3,2,1", echo=_quiet)
    from app.journal.models import db
    with db.engine.connect() as conn:
        d = jt.table_digests(conn, transfer._tables())
    assert {n: d[n]["digest"] for n in jt.TABLE_NAMES} == \
        {n: header["tables"][n]["digest"] for n in jt.TABLE_NAMES}
    assert sys.version_info >= (3, 10)
