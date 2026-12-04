"""Store the trainee's optional root-cause diagnosis on the run (US-21, FR-29)."""

import sqlalchemy as sa
from alembic import op

revision = "3c8d4e1f2a6b"
down_revision = "5b1e7c2d9a40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("trainee_diagnosis", sa.Text(), nullable=True))
    op.add_column(
        "runs", sa.Column("trainee_diagnosed_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("runs", "trainee_diagnosed_at")
    op.drop_column("runs", "trainee_diagnosis")
