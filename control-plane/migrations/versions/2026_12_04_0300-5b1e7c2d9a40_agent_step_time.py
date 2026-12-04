"""Record when each agent step happened, so the Live Console can place it in the feed (US-03)."""

import sqlalchemy as sa
from alembic import op

revision = "5b1e7c2d9a40"
down_revision = "ee9d1599484c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_steps",
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_steps", "created_at")
