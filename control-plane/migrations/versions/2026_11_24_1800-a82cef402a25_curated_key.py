"""Add stable keys for curated scenario imports."""

import sqlalchemy as sa
from alembic import op

revision = "a82cef402a25"
down_revision = "8899776f96b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("scenario_specs", sa.Column("curated_key", sa.String(100), nullable=True))
    op.create_unique_constraint("uq_scenario_specs_curated_key", "scenario_specs", ["curated_key"])


def downgrade() -> None:
    op.drop_constraint("uq_scenario_specs_curated_key", "scenario_specs", type_="unique")
    op.drop_column("scenario_specs", "curated_key")
