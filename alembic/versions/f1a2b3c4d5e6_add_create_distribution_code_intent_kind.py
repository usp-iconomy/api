"""add create_distribution_code intent kind

Postgres can add an ENUM value but not remove one, so `downgrade` is a no-op
rather than a lie. Dropping the value would need the type rebuilt and every
dependent column rewritten, which is not worth it for an additive change.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f1a2b3c4d5e6"
down_revision: str | None = "ea265807e761"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_VALUE = "create_distribution_code"
ENUM_NAME = "onchain_intent_kind"


def upgrade() -> None:
    op.execute(f"ALTER TYPE {ENUM_NAME} ADD VALUE IF NOT EXISTS '{NEW_VALUE}'")


def downgrade() -> None:
    # Intentionally empty — see the module docstring.
    pass
