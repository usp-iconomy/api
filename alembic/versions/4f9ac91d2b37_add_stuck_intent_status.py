"""add a terminal state for intents with no receipt

Revision ID: 4f9ac91d2b37
Revises: deb85da75985
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4f9ac91d2b37"
down_revision: str | None = "deb85da75985"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE onchain_intent_status ADD VALUE IF NOT EXISTS 'stuck'")


def downgrade() -> None:
    # PostgreSQL enum values cannot be removed without rebuilding the type.
    pass
