"""Snapshot responder tool-call limits on runs."""

import sqlalchemy as sa
from alembic import op

revision = "b53c921ac004"
down_revision = "73028c4f8781"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("tool_calls_cap", sa.Integer(), nullable=True))
    # Existing runs predate budget snapshots; use the built-in limits at this revision.
    op.execute("UPDATE runs SET tool_calls_cap = CASE WHEN responder = 'multi' THEN 26 ELSE 10 END")


def downgrade() -> None:
    op.drop_column("runs", "tool_calls_cap")
