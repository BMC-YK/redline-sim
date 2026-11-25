"""merge gate and decision-run migrations

Revision ID: 79a369b64353
Revises: 8899776f96b1, 0b2bbef90b35
Create Date: 2026-11-25 04:45:19.194402

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "79a369b64353"
down_revision: str | Sequence[str] | None = ("8899776f96b1", "0b2bbef90b35")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
