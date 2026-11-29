"""Merge regulation corpus and session metadata migrations.

Revision ID: 9f1d2a7c6e30
Revises: c4e8a1f37b20, 6ded79fc91c6
"""

from collections.abc import Sequence

revision: str = "9f1d2a7c6e30"
down_revision: str | Sequence[str] | None = ("c4e8a1f37b20", "6ded79fc91c6")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
