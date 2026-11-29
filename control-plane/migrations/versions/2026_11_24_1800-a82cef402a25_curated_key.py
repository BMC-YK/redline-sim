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
    op.execute("LOCK TABLE scenario_specs IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM scenario_specs WHERE curated_key IS NOT NULL) "
        "THEN RAISE EXCEPTION 'Cannot downgrade after curated scenarios have been imported'; "
        "END IF; END $$"
    )
    op.drop_constraint("uq_scenario_specs_curated_key", "scenario_specs", type_="unique")
    op.drop_column("scenario_specs", "curated_key")
