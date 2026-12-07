"""add name to distribution codes

Admins label a code by audience or partner; codes minted on publish have none.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7c1d2e3f4a5"
down_revision: str | None = "a3d5e7f9b1c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("distribution_codes", sa.Column("name", sa.String(length=120), nullable=True))


def downgrade() -> None:
    op.drop_column("distribution_codes", "name")
