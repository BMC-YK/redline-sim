"""Keep each responder's reported tool calls and LLM cost on the run (US-08)."""

import sqlalchemy as sa
from alembic import op

revision = "ee9d1599484c"
down_revision = "c53d721ab005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("responder_tool_calls", sa.Integer(), nullable=True))
    op.add_column("runs", sa.Column("responder_cost_usd", sa.Numeric(10, 4), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "responder_cost_usd")
    op.drop_column("runs", "responder_tool_calls")
