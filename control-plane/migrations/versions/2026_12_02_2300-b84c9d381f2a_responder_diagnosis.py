"""Keep the responder's final diagnosis on the run."""

import sqlalchemy as sa
from alembic import op

revision = "b84c9d381f2a"
down_revision = "3cf76ab18f40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("responder_diagnosis", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "responder_diagnosis")
