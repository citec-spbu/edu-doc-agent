"""Distinguish stream executions across ARQ redeliveries.

Revision ID: c3a617f942be
Revises: 62a0cc52b5cd
"""

import sqlalchemy as sa

from alembic import op

revision = "c3a617f942be"
down_revision = "62a0cc52b5cd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runs", sa.Column("stream_attempt", sa.Integer(), nullable=False, server_default="0")
    )
    op.create_check_constraint("ck_runs_stream_attempt_nonnegative", "runs", "stream_attempt >= 0")


def downgrade() -> None:
    op.drop_constraint("ck_runs_stream_attempt_nonnegative", "runs", type_="check")
    op.drop_column("runs", "stream_attempt")
