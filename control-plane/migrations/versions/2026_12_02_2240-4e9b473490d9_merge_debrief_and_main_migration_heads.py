"""merge debrief and main migration heads

Revision ID: 4e9b473490d9
Revises: b84c9d381f2a, 73028c4f8781
Create Date: 2026-12-02 22:40:49.287025

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "4e9b473490d9"
down_revision: str | Sequence[str] | None = ("b84c9d381f2a", "73028c4f8781")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
