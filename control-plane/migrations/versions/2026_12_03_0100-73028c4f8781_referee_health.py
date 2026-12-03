"""Keep the post-run health check on the referee record (US-16)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "73028c4f8781"
down_revision = "3cf76ab18f40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("referee_records", sa.Column("health", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("referee_records", "health")
