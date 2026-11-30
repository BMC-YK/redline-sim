"""Reserve the shared drill environment in PostgreSQL."""

import sqlalchemy as sa
from alembic import op

revision = "5ec3a974bb18"
down_revision = "a82cef402a25"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_reservations",
        sa.Column("slot", sa.Integer(), nullable=False, autoincrement=False),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("owner", sa.String(length=32), nullable=True),
        sa.Column("phase", sa.String(length=24), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=True),
        sa.CheckConstraint("slot = 1", name="ck_run_reservations_single_slot"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], name="fk_run_reservations_run_id_runs"),
        sa.PrimaryKeyConstraint("slot", name="pk_run_reservations"),
    )


def downgrade() -> None:
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM run_reservations WHERE run_id IS NOT NULL) "
        "THEN RAISE EXCEPTION 'Resolve the active run reservation before downgrading'; "
        "END IF; END $$"
    )
    op.drop_table("run_reservations")
