"""Persist chat submissions, visibility and shared pins.

Revision ID: 62a0cc52b5cd
Revises: e5a2d9c41f07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "62a0cc52b5cd"
down_revision: str | Sequence[str] | None = "e5a2d9c41f07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("cancel_requested_at", sa.DateTime(timezone=True)))
    op.add_column("runs", sa.Column("graph_thread_id", sa.Text()))
    op.add_column("runs", sa.Column("active_graph_thread_id", sa.Text()))
    op.add_column("runs", sa.Column("retired_graph_thread_ids", sa.ARRAY(sa.Text())))
    op.add_column(
        "runs", sa.Column("last_workspace_cleanup_attempt_at", sa.DateTime(timezone=True))
    )
    op.create_index(
        "ix_runs_retired_graph_threads",
        "runs",
        [sa.text("coalesce(last_workspace_cleanup_attempt_at, created_at)"), "id"],
        postgresql_where=sa.text("retired_graph_thread_ids IS NOT NULL"),
    )
    op.drop_constraint("ck_sessions_status", "sessions", type_="check")
    op.create_check_constraint(
        "ck_sessions_status", "sessions", "status IN ('active', 'archived', 'deleted')"
    )
    op.add_column(
        "sessions", sa.Column("pinned", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.create_check_constraint(
        "ck_sessions_pinned_active", "sessions", "NOT pinned OR status = 'active'"
    )
    op.alter_column("messages", "run_id", existing_type=sa.Uuid(), nullable=True)
    op.create_check_constraint(
        "ck_messages_detached_user",
        "messages",
        "run_id IS NOT NULL OR (role = 'user' AND sequence = 0)",
    )
    op.add_column(
        "messages",
        sa.Column("attachments", JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
    )
    op.add_column("messages", sa.Column("submission_fingerprint", sa.String(64), nullable=True))
    op.add_column(
        "messages",
        sa.Column(
            "upload_receipts", JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_runs_retired_graph_threads", table_name="runs")
    op.drop_column("runs", "last_workspace_cleanup_attempt_at")
    op.drop_column("runs", "retired_graph_thread_ids")
    op.drop_column("runs", "active_graph_thread_id")
    op.drop_column("runs", "graph_thread_id")
    op.drop_column("runs", "cancel_requested_at")
    op.drop_column("messages", "upload_receipts")
    op.drop_column("messages", "submission_fingerprint")
    op.drop_column("messages", "attachments")
    # PostgreSQL отклонит откат при наличии отправок без запуска или удалённых чатов.
    # Иначе пришлось бы удалять сообщения или возвращать удалённые чаты в интерфейс.
    op.alter_column("messages", "run_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_constraint("ck_messages_detached_user", "messages", type_="check")
    op.drop_constraint("ck_sessions_pinned_active", "sessions", type_="check")
    op.drop_column("sessions", "pinned")
    op.drop_constraint("ck_sessions_status", "sessions", type_="check")
    op.create_check_constraint("ck_sessions_status", "sessions", "status IN ('active', 'archived')")
