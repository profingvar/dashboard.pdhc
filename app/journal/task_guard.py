"""journal_task's guard, enforced by the DATABASE (#1056; moved from record.pdhc, #1064).

A vidimering task is not append-only — its status moves once — but what may
move is narrow, and plan principle 3 puts that rule in the database, not only
in the code (the append-only pattern of app/journal/append_only.py):

  * no row is ever DELETED (nor TRUNCATEd);
  * the identity columns never change: which version of which result, for
    which patient, owned by whom, at which unit, made when, showing what;
  * a task that is `completed` or `cancelled` cannot change AT ALL — so a
    vidimering cannot be undone, and a superseded task cannot be reopened;
  * while `requested`, only the status (to completed / cancelled), its reason
    and pointer, the completion fields and the limit verdict may be set.

The row CHECKs in app/journal/models.TASK_CHECKS add the shape (a completed task
names its vidimering event, a cancelled one its reason).

Postgres DDL is executed by jrnl1064a and by `after_create` for create_all; the
SQLite triggers are the test emulation, as in append_only.
"""
from __future__ import annotations

from sqlalchemy import event, text

TABLE = "journal_task"
#: never change after INSERT
IMMUTABLE = ("guid", "authored_on", "focus_id", "focus_version", "focus_ref",
             "observation_status", "patient_guid", "owner_user_guid", "owner_display",
             "unit_guid", "service_request_guid", "feed_seq", "snapshot")


def pg_ddl() -> list[str]:
    changed = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in IMMUTABLE)
    return [
        f"""CREATE OR REPLACE FUNCTION {TABLE}_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION '{TABLE} is guarded (dashboard.pdhc): DELETE refused';
  END IF;
  IF OLD.status <> 'requested' THEN
    RAISE EXCEPTION '{TABLE} is guarded (dashboard.pdhc): a % task cannot change', OLD.status;
  END IF;
  IF {changed} THEN
    RAISE EXCEPTION '{TABLE} is guarded (dashboard.pdhc): identity columns cannot change';
  END IF;
  RETURN NEW;
END $$""",
        f"DROP TRIGGER IF EXISTS {TABLE}_guard_trg ON {TABLE}",
        f"CREATE TRIGGER {TABLE}_guard_trg BEFORE UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {TABLE}_guard()",
        f"""CREATE OR REPLACE FUNCTION {TABLE}_no_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '{TABLE} is guarded (dashboard.pdhc): TRUNCATE refused';
END $$""",
        f"DROP TRIGGER IF EXISTS {TABLE}_guard_trunc ON {TABLE}",
        f"CREATE TRIGGER {TABLE}_guard_trunc BEFORE TRUNCATE ON {TABLE} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {TABLE}_no_truncate()",
    ]


def sqlite_ddl() -> list[str]:
    changed = " OR ".join(f"NEW.{c} IS NOT OLD.{c}" for c in IMMUTABLE)
    return [
        f"""CREATE TRIGGER IF NOT EXISTS {TABLE}_no_delete BEFORE DELETE ON {TABLE}
BEGIN SELECT RAISE(ABORT, '{TABLE} is guarded (dashboard.pdhc): DELETE refused'); END""",
        f"""CREATE TRIGGER IF NOT EXISTS {TABLE}_closed BEFORE UPDATE ON {TABLE}
WHEN OLD.status <> 'requested'
BEGIN SELECT RAISE(ABORT, '{TABLE} is guarded (dashboard.pdhc): a closed task cannot change'); END""",
        f"""CREATE TRIGGER IF NOT EXISTS {TABLE}_identity BEFORE UPDATE ON {TABLE}
WHEN {changed}
BEGIN SELECT RAISE(ABORT, '{TABLE} is guarded (dashboard.pdhc): identity columns cannot change'); END""",
    ]


def ddl_for(dialect: str) -> list[str]:
    if dialect == "postgresql":
        return pg_ddl()
    if dialect == "sqlite":
        return sqlite_ddl()
    return []


def install(model) -> None:
    @event.listens_for(model.__table__, "after_create")
    def _ddl(target, connection, **kw):
        for stmt in ddl_for(connection.dialect.name):
            connection.execute(text(stmt))
