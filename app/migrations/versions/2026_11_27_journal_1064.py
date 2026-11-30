"""the journal moves in from record.pdhc: journal_provenance, journal_task,
vidimering_cursor, journal_cutover; dashboard_audit becomes append-only (#1064)

Revision ID: jrnl1064a
Revises: drop0719cache01
Create Date: 2026-11-27 18:00:00

MOVED, NOT CHANGED. The three tables are created in their FINAL form in
record.pdhc — what rec0002jprov + rec0003vidim + rec0004beslut add up to:
the same names, columns, types and server defaults, every CHECK in
app/journal/models.PROVENANCE_CHECKS_1064A (ck_jprov_su_actions in its rec0004 V2
form; ck_jprov_kind/ck_jprov_beslut_role in their #1057 form, which jrnl1065a
widens) and TASK_CHECKS, the unique constraints and the indexes. The CHECK
text is imported from the model, as record's migrations did, so create_all
and this revision cannot drift.

Triggers (messages say "(dashboard.pdhc)"):
  journal_provenance  append-only: UPDATE/DELETE row trigger + TRUNCATE
  journal_task        guard: no DELETE/TRUNCATE, identity fixed, closed frozen
  journal_cutover     append-only (new: the switch, written once by the import)
  dashboard_audit     append-only (B6): the journal's write log lands here and
                      no code updates or deletes a row

DOWNGRADE is allowed ONLY while all four journal tables are empty — it keeps
step 3 reversible before data exists and refuses once the journal holds a
single row. It never touches dashboard_audit's rows, only its trigger.

Revision id is 9 characters: alembic_version is varchar(32).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.journal import append_only, task_guard
from app.journal.models import PROVENANCE_CHECKS_1064A as PROVENANCE_CHECKS, TASK_CHECKS

revision = "jrnl1064a"
down_revision = "drop0719cache01"
branch_labels = None
depends_on = None

JOURNAL_TABLES = ("journal_provenance", "journal_task", "vidimering_cursor", "journal_cutover")


def _json():
    return sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade():
    dialect = op.get_bind().dialect.name
    op.create_table(
        "journal_provenance",
        sa.Column("guid", sa.String(36), primary_key=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("activity", sa.String(32), nullable=False),
        sa.Column("target_type", sa.String(40), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("target_version", sa.Integer(), nullable=False),
        sa.Column("target_ref", sa.String(160), nullable=False),
        sa.Column("patient_guid", sa.String(36), nullable=False),
        sa.Column("encounter_guid", sa.String(36), nullable=True),
        sa.Column("agent_user_guid", sa.String(128), nullable=False),
        sa.Column("agent_display", sa.String(256), nullable=True),
        sa.Column("agent_role", sa.String(16), nullable=False),
        sa.Column("agent_hsa_id", sa.String(31), nullable=True),
        sa.Column("agent_legitimation", sa.String(40), nullable=True),
        sa.Column("unit_guid", sa.String(36), nullable=True),
        sa.Column("unit_name", sa.String(256), nullable=True),
        sa.Column("care_organisation_guid", sa.String(36), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("second_factor_method", sa.String(32), nullable=True),
        sa.Column("second_factor_verified_at", sa.String(64), nullable=True),
        sa.Column("session_id", sa.String(128), nullable=True),
        sa.Column("based_on_task_guid", sa.String(36), nullable=True),
        sa.Column("post_kind", sa.String(16), nullable=True),
        *[sa.CheckConstraint(sql, name=name) for name, sql in PROVENANCE_CHECKS],
        sa.UniqueConstraint("target_ref", "activity", "agent_user_guid",
                            name="uq_jprov_once_per_person"),
    )
    for col in ("recorded_at", "target_id", "patient_guid", "encounter_guid",
                "based_on_task_guid"):
        op.create_index(f"ix_journal_provenance_{col}", "journal_provenance", [col])
    for stmt in append_only.ddl_for("journal_provenance", dialect):
        op.execute(stmt)

    op.create_table(
        "journal_task",
        sa.Column("guid", sa.String(36), primary_key=True),
        sa.Column("authored_on", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("last_modified", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("status", sa.String(16), nullable=False, server_default="requested"),
        sa.Column("status_reason", sa.String(32), nullable=True),
        sa.Column("superseded_by_task_guid", sa.String(36), nullable=True),
        sa.Column("focus_id", sa.String(64), nullable=False),
        sa.Column("focus_version", sa.Integer(), nullable=False),
        sa.Column("focus_ref", sa.String(160), nullable=False),
        sa.Column("observation_status", sa.String(16), nullable=False),
        sa.Column("patient_guid", sa.String(36), nullable=False),
        sa.Column("owner_user_guid", sa.String(128), nullable=True),
        sa.Column("owner_display", sa.String(256), nullable=True),
        sa.Column("unit_guid", sa.String(36), nullable=True),
        sa.Column("service_request_guid", sa.String(64), nullable=True),
        sa.Column("feed_seq", sa.BigInteger(), nullable=True),
        sa.Column("snapshot", _json(), nullable=False),
        sa.Column("priority", sa.String(8), nullable=False, server_default="urgent"),
        sa.Column("limit_state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("limit_basis", _json(), nullable=True),
        sa.Column("limit_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_by_user_guid", sa.String(128), nullable=True),
        sa.Column("completed_by_display", sa.String(256), nullable=True),
        sa.Column("vidimering_event_guid", sa.String(36), nullable=True),
        *[sa.CheckConstraint(sql, name=n) for n, sql in TASK_CHECKS],
        sa.UniqueConstraint("focus_ref", name="uq_jtask_one_per_version"),
    )
    for col in ("authored_on", "status", "focus_id", "patient_guid", "owner_user_guid",
                "unit_guid"):
        op.create_index(f"ix_journal_task_{col}", "journal_task", [col])
    for stmt in task_guard.ddl_for(dialect):
        op.execute(stmt)

    op.create_table(
        "vidimering_cursor",
        sa.Column("feed", sa.String(32), primary_key=True),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("initialised_as", sa.String(16), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )

    op.create_table(
        "journal_cutover",
        sa.Column("guid", sa.String(36), primary_key=True),
        sa.Column("cut_over_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("source_service", sa.String(64), nullable=False),
        sa.Column("export_generated_at", sa.String(64), nullable=True),
        sa.Column("counts", _json(), nullable=False),
        sa.Column("digests", _json(), nullable=False),
        sa.Column("imported_by", sa.String(128), nullable=True),
    )
    for stmt in append_only.ddl_for("journal_cutover", dialect):
        op.execute(stmt)

    # B6: dashboard_audit append-only. Adding a trigger rewrites no row.
    for stmt in append_only.ddl_for("dashboard_audit", dialect):
        op.execute(stmt)


def _drop_trigger_sql(table: str, dialect: str) -> list[str]:
    if dialect == "postgresql":
        fn = f"{table}_append_only"
        return [f"DROP TRIGGER IF EXISTS {fn}_trg ON {table}",
                f"DROP TRIGGER IF EXISTS {fn}_trunc ON {table}",
                f"DROP FUNCTION IF EXISTS {fn}()"]
    if dialect == "sqlite":
        return [f"DROP TRIGGER IF EXISTS {table}_no_update",
                f"DROP TRIGGER IF EXISTS {table}_no_delete"]
    return []


def downgrade():
    bind = op.get_bind()
    held = {t: bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar()
            for t in JOURNAL_TABLES}
    if any(held.values()):
        raise RuntimeError(
            "jrnl1064a cannot be downgraded: the journal holds rows "
            + ", ".join(f"{t}={n}" for t, n in held.items())
            + ". They are the legal record; removing them is an operator decision in psql.")
    dialect = bind.dialect.name
    for stmt in _drop_trigger_sql("dashboard_audit", dialect):
        op.execute(stmt)
    for t in ("journal_cutover", "vidimering_cursor", "journal_task", "journal_provenance"):
        op.drop_table(t)
    if dialect == "postgresql":
        for fn in ("journal_provenance_append_only", "journal_cutover_append_only",
                   "journal_task_guard", "journal_task_no_truncate"):
            op.execute(f"DROP FUNCTION IF EXISTS {fn}()")
