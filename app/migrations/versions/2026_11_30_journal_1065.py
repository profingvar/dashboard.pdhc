"""care-plan notes and the inbox (#1065): post_kind 'vardplan'; journal_recipient
and inbox_event

Revision ID: jrnl1065a
Revises: jrnl1064a
Create Date: 2026-11-30 12:00:00

1. ck_jprov_kind is widened from `post_kind = 'beslut'` to
   `post_kind IN ('beslut', 'vardplan')` (both on a ClinicalImpression).
   ck_jprov_beslut_role is narrowed to what it always meant — a DECISION's
   events by a läkare or an SU — because its #1057 form ("post_kind IS NULL OR
   doctor/SU") would refuse a sjuksköterska's care-plan note. Both swaps are
   DROP + ADD of a CHECK; Postgres validates the new form against every row
   (all rows have post_kind NULL or 'beslut', which both new forms accept).
2. journal_recipient (the functional addresses) and inbox_event (read /
   acknowledged), both APPEND-ONLY by trigger like journal_provenance.

Postgres only: production and the PG test run it; SQLite (the unit suite)
uses create_all, and a CHECK swap on SQLite would mean a table rebuild that
drops journal_provenance's triggers.

DOWNGRADE: refused while any row is a care-plan note or the inbox tables
hold rows (the legal record); otherwise restores the #1057 CHECKs and drops
the two tables.

Revision id is 9 characters: alembic_version is varchar(32).
"""
from alembic import op
import sqlalchemy as sa

from app.journal import append_only
# RECIPIENT_CHECKS_1065A: the CHECKs as this revision created them (deployed
# 2026-11-30); jrnl1065b widens ck_jrcpt_role, and the model follows that.
from app.journal.models import (BESLUT_ROLE_V1, BESLUT_ROLE_V2, INBOX_EVENT_CHECKS, KIND_V1,
                                KIND_V2, RECIPIENT_CHECKS_1065A as RECIPIENT_CHECKS)

revision = "jrnl1065a"
down_revision = "jrnl1064a"
branch_labels = None
depends_on = None

NEW_TABLES = ("inbox_event", "journal_recipient")


def _swap(kind: str, role: str):
    op.execute("ALTER TABLE journal_provenance DROP CONSTRAINT ck_jprov_kind")
    op.execute(f"ALTER TABLE journal_provenance ADD CONSTRAINT ck_jprov_kind CHECK ({kind})")
    op.execute("ALTER TABLE journal_provenance DROP CONSTRAINT ck_jprov_beslut_role")
    op.execute(f"ALTER TABLE journal_provenance ADD CONSTRAINT ck_jprov_beslut_role "
               f"CHECK ({role})")


def upgrade():
    dialect = op.get_bind().dialect.name
    if dialect != "postgresql":
        raise RuntimeError("jrnl1065a runs on Postgres only (SQLite uses create_all)")
    _swap(KIND_V2, BESLUT_ROLE_V2)

    op.create_table(
        "journal_recipient",
        sa.Column("guid", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("patient_guid", sa.String(36), nullable=False),
        sa.Column("post_type", sa.String(40), nullable=False),
        sa.Column("post_id", sa.String(36), nullable=False),
        sa.Column("post_version", sa.Integer(), nullable=False),
        sa.Column("post_ref", sa.String(160), nullable=False),
        sa.Column("post_kind", sa.String(16), nullable=True),
        sa.Column("encounter_guid", sa.String(36), nullable=True),
        sa.Column("care_unit_guid", sa.String(36), nullable=False),
        sa.Column("care_unit_name", sa.String(256), nullable=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("sender_user_guid", sa.String(128), nullable=False),
        sa.Column("sender_display", sa.String(256), nullable=True),
        sa.Column("sender_role", sa.String(16), nullable=False),
        sa.Column("sender_unit_guid", sa.String(36), nullable=False),
        sa.Column("provenance_guid", sa.String(36), nullable=False),
        *[sa.CheckConstraint(sql, name=name) for name, sql in RECIPIENT_CHECKS],
        sa.UniqueConstraint("post_ref", "care_unit_guid", "role", name="uq_jrcpt_once"),
    )
    for col in ("created_at", "patient_guid", "post_id", "care_unit_guid", "role"):
        op.create_index(f"ix_journal_recipient_{col}", "journal_recipient", [col])

    op.create_table(
        "inbox_event",
        sa.Column("guid", sa.String(36), primary_key=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("user_guid", sa.String(128), nullable=False),
        sa.Column("recipient_guid", sa.String(36), nullable=False),
        sa.Column("post_ref", sa.String(160), nullable=False),
        sa.Column("patient_guid", sa.String(36), nullable=False),
        sa.Column("event", sa.String(16), nullable=False),
        sa.Column("care_unit_guid", sa.String(36), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("session_id", sa.String(128), nullable=True),
        *[sa.CheckConstraint(sql, name=name) for name, sql in INBOX_EVENT_CHECKS],
        sa.UniqueConstraint("user_guid", "post_ref", "event", name="uq_inbox_once"),
    )
    for col in ("user_guid", "recipient_guid"):
        op.create_index(f"ix_inbox_event_{col}", "inbox_event", [col])

    for t in NEW_TABLES:
        for stmt in append_only.ddl_for(t, dialect):
            op.execute(stmt)


def downgrade():
    bind = op.get_bind()
    held = {t: bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar() for t in NEW_TABLES}
    held["vardplan events"] = bind.execute(sa.text(
        "SELECT count(*) FROM journal_provenance WHERE post_kind = 'vardplan'")).scalar()
    if any(held.values()):
        raise RuntimeError(
            "jrnl1065a cannot be downgraded: "
            + ", ".join(f"{t}={n}" for t, n in held.items())
            + ". They are the legal record; removing them is an operator decision in psql.")
    for t in NEW_TABLES:
        fn = f"{t}_append_only"
        op.execute(f"DROP TRIGGER IF EXISTS {fn}_trg ON {t}")
        op.execute(f"DROP TRIGGER IF EXISTS {fn}_trunc ON {t}")
        op.drop_table(t)
        op.execute(f"DROP FUNCTION IF EXISTS {fn}()")
    _swap(KIND_V1, BESLUT_ROLE_V1)
