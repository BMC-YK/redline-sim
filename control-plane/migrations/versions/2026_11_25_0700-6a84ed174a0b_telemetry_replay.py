"""Persist threshold alerts beside their triggering telemetry sample."""

import sqlalchemy as sa
from alembic import op

revision = "6a84ed174a0b"
down_revision = "79a369b64353"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("telemetry", sa.Column("alert_threshold", sa.Double(), nullable=True))
    op.create_index("ix_telemetry_run_id_id", "telemetry", ["run_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_telemetry_run_id_id", table_name="telemetry")
    op.drop_column("telemetry", "alert_threshold")
