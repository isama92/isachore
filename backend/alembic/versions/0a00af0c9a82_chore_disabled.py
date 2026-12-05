"""chore disabled

Revision ID: 0a00af0c9a82
Revises: f3a1d6c84b20
Create Date: 2026-12-05 22:48:49.238549

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0a00af0c9a82"
down_revision: str | Sequence[str] | None = "f3a1d6c84b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # `server_default` plus NOT NULL makes every existing row valid in one pass, and a constant
    # default keeps Postgres on its metadata-only fast path. False is every chore before this
    # column, so no backfill.
    op.add_column(
        "chores",
        sa.Column("disabled", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("chores", "disabled")
