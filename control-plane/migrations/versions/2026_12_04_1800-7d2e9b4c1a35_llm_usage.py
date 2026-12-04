"""Record what the Red Director and the Scribe cost: model, tokens and cost (US-08)."""

import sqlalchemy as sa
from alembic import op

revision = "7d2e9b4c1a35"
down_revision = "3c8d4e1f2a6b"
branch_labels = None
depends_on = None

USAGE = (
    (
        "scenario_specs",
        "generation_model",
        "generation_input_tokens",
        "generation_output_tokens",
        "generation_cost_usd",
    ),
    ("postmortems", "model", "input_tokens", "output_tokens", "cost_usd"),
)


def upgrade() -> None:
    for table, model, tokens_in, tokens_out, cost in USAGE:
        op.add_column(table, sa.Column(model, sa.String(100), nullable=True))
        op.add_column(table, sa.Column(tokens_in, sa.Integer(), nullable=True))
        op.add_column(table, sa.Column(tokens_out, sa.Integer(), nullable=True))
        op.add_column(table, sa.Column(cost, sa.Numeric(10, 4), nullable=True))


def downgrade() -> None:
    for table, *columns in USAGE:
        for column in reversed(columns):
            op.drop_column(table, column)
