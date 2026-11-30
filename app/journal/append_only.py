"""Append-only tables, enforced by the DATABASE (moved from record.pdhc, #1064).

  journal_provenance  every journal event: signed, corrected, voided, vidimerad
  journal_cutover     the one row that turned the journal on (#1064 step 5)
  dashboard_audit     dashboard's PDL read log, which now also carries the
                      journal's write log (B6, #1064)

Three layers, as in record.pdhc (and cdr's history_guard, #984):

  1. no code path updates or deletes these rows;
  2. a SQLAlchemy event raises on UPDATE or DELETE of a guarded class;
  3. a trigger on both backends, which holds against raw SQL (and a
     statement trigger refuses TRUNCATE on Postgres).

There is NO purge escape. Removing a row is an operator decision taken in
psql with the trigger dropped deliberately, not a code path.

The Postgres DDL is executed by the Alembic migration (jrnl1064a) and, for
`create_all` in tests, by the `after_create` hook below. The SQLite triggers
are the test emulation.
"""
from __future__ import annotations

from sqlalchemy import event, text

GUARDED_TABLES = ("journal_provenance", "journal_cutover", "dashboard_audit",
                  "journal_recipient", "inbox_event")   # #1065


class AppendOnlyViolation(RuntimeError):
    pass


def pg_ddl(table: str) -> list[str]:
    fn = f"{table}_append_only"
    return [
        f"""CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '{table} is append-only (dashboard.pdhc): % refused', TG_OP;
END $$""",
        f"DROP TRIGGER IF EXISTS {fn}_trg ON {table}",
        f"CREATE TRIGGER {fn}_trg BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {fn}()",
        # TRUNCATE bypasses row triggers; refuse it with a statement trigger.
        f"DROP TRIGGER IF EXISTS {fn}_trunc ON {table}",
        f"CREATE TRIGGER {fn}_trunc BEFORE TRUNCATE ON {table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {fn}()",
    ]


def sqlite_ddl(table: str) -> list[str]:
    return [
        f"""CREATE TRIGGER IF NOT EXISTS {table}_no_update BEFORE UPDATE ON {table}
BEGIN SELECT RAISE(ABORT, '{table} is append-only (dashboard.pdhc): UPDATE refused'); END""",
        f"""CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table}
BEGIN SELECT RAISE(ABORT, '{table} is append-only (dashboard.pdhc): DELETE refused'); END""",
    ]


def ddl_for(table: str, dialect: str) -> list[str]:
    if dialect == "postgresql":
        return pg_ddl(table)
    if dialect == "sqlite":
        return sqlite_ddl(table)
    return []


def install(models: list) -> None:
    """ORM guard + create_all DDL on each guarded model class."""
    for cls in models:
        table = cls.__table__
        assert table.name in GUARDED_TABLES, table.name

        @event.listens_for(cls, "before_update", propagate=True)
        def _no_update(mapper, connection, target, _t=table.name):
            raise AppendOnlyViolation(f"{_t} is append-only: UPDATE refused")

        @event.listens_for(cls, "before_delete", propagate=True)
        def _no_delete(mapper, connection, target, _t=table.name):
            raise AppendOnlyViolation(f"{_t} is append-only: DELETE refused")

        @event.listens_for(table, "after_create")
        def _ddl(target, connection, **kw):
            for stmt in ddl_for(target.name, connection.dialect.name):
                connection.execute(text(stmt))
