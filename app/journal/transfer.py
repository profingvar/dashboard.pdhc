"""`flask journal-import` and `flask journal-digest` in dashboard.pdhc (#1064 step 4).

  flask journal-import FILE
      DRY RUN (the default): reads the file, checks every table's count and
      the digest of the file's rows against its header, then inserts
      everything in a transaction that is ROLLED BACK — so the CHECK
      constraints are tried for real and nothing stays.
  flask journal-import FILE --apply --expect P,T,C
      ONE transaction: the same inserts, the digest recomputed FROM THE
      DATABASE inside it, and the journal_cutover row written LAST. Any
      difference aborts everything. Rerunning a successful import skips every
      identical row and writes no second cutover row.
  flask journal-digest
      counts and digest per table, from this database.

The rows move unchanged (app/journal_transfer.py, byte-identical with
record.pdhc's copy). Only `--apply` turns the journal on.
"""
from __future__ import annotations

import uuid

import click

from app import journal_transfer as jt


def _tables():
    from app.journal.models import JournalEvent, JournalTask, VidimeringCursor
    return {"journal_provenance": JournalEvent.__table__,
            "journal_task": JournalTask.__table__,
            "vidimering_cursor": VidimeringCursor.__table__}


def _read(path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        return f.read().splitlines()


def run_import(path: str, *, apply: bool, expect: str | None, imported_by: str | None = None,
               echo=click.echo) -> dict:
    """The command's body, callable from tests. Raises jt.TransferError."""
    from app.journal.models import JournalCutover, db
    tables = _tables()
    header, rows = jt.parse_lines(_read(path), tables)
    if apply:
        if not expect:
            raise jt.TransferError("--apply needs --expect P,T,C (the counts you expect)")
        jt.check_expect(header, jt.parse_expect(expect))
    elif expect:
        jt.check_expect(header, jt.parse_expect(expect))
    counts = {n: header["tables"][n]["count"] for n in jt.TABLE_NAMES}
    digests = {n: header["tables"][n]["digest"] for n in jt.TABLE_NAMES}
    echo(f"file: {header.get('source_service')} {header.get('generated_at')}")
    for n in jt.TABLE_NAMES:
        echo(f"  {n}: {counts[n]} rows, digest {digests[n]}")
    db.session.remove()
    conn = db.engine.connect()
    trans = conn.begin()
    try:
        result = jt.import_rows(conn, tables, header, rows)
        already = conn.execute(JournalCutover.__table__.select()).first() is not None
        if apply and not already:
            conn.execute(JournalCutover.__table__.insert().values(
                guid=str(uuid.uuid4()),
                source_service=str(header.get("source_service") or "")[:64],
                export_generated_at=str(header.get("generated_at") or "")[:64],
                counts=counts, digests=digests,
                imported_by=(imported_by or None)))
        if apply:
            trans.commit()
        else:
            trans.rollback()
    except Exception:
        trans.rollback()
        raise
    finally:
        conn.close()
    for n in jt.TABLE_NAMES:
        echo(f"  {n}: {result[n]['inserted']} inserted, {result[n]['skipped']} already present")
    if apply:
        echo("imported " + "/".join(str(counts[n]) for n in jt.TABLE_NAMES)
             + ", digest equal, " + ("cutover already written earlier" if already
                                     else "cutover written"))
    else:
        echo("dry run: the rows fit (CHECKs tried), digests equal; rolled back, nothing kept")
    return {"result": result, "counts": counts, "digests": digests, "applied": apply,
            "cutover_existed": already}


def register_cli(app) -> None:
    @app.cli.command("journal-import")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    @click.option("--apply", is_flag=True, help="Commit (default: dry run, rolled back).")
    @click.option("--expect", default=None, help="P,T,C: the row counts you expect.")
    @click.option("--by", "imported_by", default=None, help="Who runs it (kept on the cutover row).")
    def journal_import(path, apply, expect, imported_by):
        """Import record.pdhc's journal export (#1064 step 5)."""
        try:
            run_import(path, apply=apply, expect=expect, imported_by=imported_by)
        except jt.TransferError as e:
            raise click.ClickException(str(e))

    @app.cli.command("journal-digest")
    def journal_digest():
        """Counts and sha256 per journal table, from this database."""
        from app.journal.models import db
        with db.engine.connect() as conn:
            d = jt.table_digests(conn, _tables())
        for n in jt.TABLE_NAMES:
            click.echo(f"{n}: {d[n]['count']} rows, digest {d[n]['digest']}")
