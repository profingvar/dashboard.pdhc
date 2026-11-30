"""#1065 C3 + C7: address roles from sso's register; the inbox as an optional
start page

Revision ID: jrnl1065b
Revises: jrnl1065a
Create Date: 2026-11-30 18:00:00

1. C3: ck_jrcpt_role pinned the three seed roles (`role IN ('doctor',
   'nurse', 'other_care')`). The address roles are now read from sso's role
   register, so the CHECK is widened to a SHAPE (models.RECIPIENT_ROLE_V2:
   lower-case, 1-64 characters, no space, never 'su_admin') and `role` in
   journal_recipient and inbox_event goes varchar(16) -> varchar(64), the
   length of sso's Role.code. Every existing row (one of the three) passes the
   new form; Postgres validates it on ADD CONSTRAINT. Widening a varchar is
   catalogue-only and fires no row trigger, so the append-only triggers are
   untouched.
2. C7: user_preference (user_guid, inbox_start, updated_at) — a person's own
   setting, updated in place; every change is logged in dashboard_audit.

Postgres only, like jrnl1065a: SQLite (the unit suite) uses create_all.

DOWNGRADE: refused while an address or inbox mark carries a role outside the
three (narrowing would make the legal record fail its own CHECK); otherwise
restores jrnl1065a's CHECK and widths and drops user_preference (settings
only: who chose the inbox as start page — the choices stay in
dashboard_audit).

Revision id is 9 characters: alembic_version is varchar(32).
"""
from alembic import op
import sqlalchemy as sa

from app.journal.models import RECIPIENT_ROLE_1065A, RECIPIENT_ROLE_V2

revision = "jrnl1065b"
down_revision = "jrnl1065a"
branch_labels = None
depends_on = None

ROLE_TABLES = ("journal_recipient", "inbox_event")


def _role_check(sql: str):
    op.execute("ALTER TABLE journal_recipient DROP CONSTRAINT ck_jrcpt_role")
    op.execute(f"ALTER TABLE journal_recipient ADD CONSTRAINT ck_jrcpt_role CHECK ({sql})")


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("jrnl1065b runs on Postgres only (SQLite uses create_all)")
    for t in ROLE_TABLES:
        op.execute(f"ALTER TABLE {t} ALTER COLUMN role TYPE varchar(64)")
    _role_check(RECIPIENT_ROLE_V2)
    op.create_table(
        "user_preference",
        sa.Column("user_guid", sa.String(128), primary_key=True),
        sa.Column("inbox_start", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )


def downgrade():
    bind = op.get_bind()
    held = {t: bind.execute(sa.text(
        f"SELECT count(*) FROM {t} WHERE role NOT IN ('doctor', 'nurse', 'other_care')"
    )).scalar() for t in ROLE_TABLES}
    if any(held.values()):
        raise RuntimeError(
            "jrnl1065b cannot be downgraded: rows with a role outside the three seed roles: "
            + ", ".join(f"{t}={n}" for t, n in held.items())
            + ". They are the legal record; narrowing the CHECK would refuse them.")
    op.drop_table("user_preference")
    _role_check(RECIPIENT_ROLE_1065A)
    for t in ROLE_TABLES:
        op.execute(f"ALTER TABLE {t} ALTER COLUMN role TYPE varchar(16)")
