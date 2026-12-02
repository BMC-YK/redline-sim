"""Record private referee evidence and durable scenario mutations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d61cd49ab594"
down_revision = "5ec3a974bb18"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE run_reservations IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM run_reservations WHERE run_id IS NOT NULL) "
        "THEN RAISE EXCEPTION 'Resolve the active run reservation on RL-26 before upgrading'; "
        "END IF; END $$"
    )
    op.create_table(
        "referee_records",
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("answer_key", postgresql.JSONB(), nullable=False),
        sa.Column("cutoff", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recovered_before_restore", sa.Boolean(), nullable=True),
        sa.Column("baseline_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scored_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["run_id"], ["runs.id"], ondelete="CASCADE", name="fk_referee_records_run_id_runs"
        ),
        sa.PrimaryKeyConstraint("run_id", name="pk_referee_records"),
    )
    op.create_table(
        "run_mutations",
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("command", sa.String(100), nullable=False),
        sa.Column("settings", postgresql.JSONB(), nullable=False),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reverted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["run_id"], ["runs.id"], ondelete="CASCADE", name="fk_run_mutations_run_id_runs"
        ),
        sa.PrimaryKeyConstraint("run_id", "sequence", name="pk_run_mutations"),
    )


def downgrade() -> None:
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM run_reservations WHERE run_id IS NOT NULL) "
        "THEN RAISE EXCEPTION 'Resolve the active run reservation first'; "
        "END IF; IF EXISTS (SELECT 1 FROM referee_records) "
        "THEN RAISE EXCEPTION 'Downgrade would remove recorded referee evidence'; "
        "END IF; END $$"
    )
    op.drop_table("run_mutations")
    op.drop_table("referee_records")
