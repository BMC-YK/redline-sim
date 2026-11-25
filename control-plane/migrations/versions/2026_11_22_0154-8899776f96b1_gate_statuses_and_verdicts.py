"""gate statuses and verdicts

Revision ID: 8899776f96b1
Revises: f7adc2f51a52
Create Date: 2026-11-22 01:54:11.112615

What the Approval Gate needs that the initial schema could not store:
- action_status gains 'failed' (target errored) and 'cancelled' (run stopped)
- verdict gains 'auto_approve' (high-risk command passed in benchmark mode)
- decisions.correct becomes nullable (the Referee fills it in later)
- actions.created_at: when the gate received it (the auto-deny timer starts here)

Autogenerate only detected the nullable change. Postgres enum values are
added and removed by hand below, because Alembic does not compare them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8899776f96b1"
down_revision: str | Sequence[str] | None = "f7adc2f51a52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("ALTER TYPE action_status ADD VALUE IF NOT EXISTS 'failed'")
    op.execute("ALTER TYPE action_status ADD VALUE IF NOT EXISTS 'cancelled'")
    op.execute("ALTER TYPE verdict ADD VALUE IF NOT EXISTS 'auto_approve'")

    op.alter_column("decisions", "correct", existing_type=sa.BOOLEAN(), nullable=True)
    op.add_column(
        "actions",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )


def _recreate_enum(name: str, values: list[str], table: str, column: str) -> None:
    """Postgres cannot drop a value from an enum, so build the old type again
    and move the column over to it."""
    op.execute(f"ALTER TYPE {name} RENAME TO {name}_old")
    quoted = ", ".join(f"'{v}'" for v in values)
    op.execute(f"CREATE TYPE {name} AS ENUM ({quoted})")
    op.execute(
        f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {name} USING {column}::text::{name}"
    )
    op.execute(f"DROP TYPE {name}_old")


def downgrade() -> None:
    """Downgrade schema. Lossy: rows using the new values are mapped to the
    closest old value first."""
    op.drop_column("actions", "created_at")
    op.execute("UPDATE decisions SET correct = false WHERE correct IS NULL")
    op.alter_column("decisions", "correct", existing_type=sa.BOOLEAN(), nullable=False)

    op.execute("UPDATE decisions SET verdict = 'approve' WHERE verdict = 'auto_approve'")
    _recreate_enum("verdict", ["approve", "deny", "timeout"], "decisions", "verdict")

    op.execute("UPDATE actions SET status = 'denied' WHERE status IN ('failed', 'cancelled')")
    _recreate_enum("action_status", ["pending", "executed", "denied"], "actions", "status")
