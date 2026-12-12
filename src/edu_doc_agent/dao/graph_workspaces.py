"""Изоляция checkpoint, Store и файлов до публикации шага в БД."""

from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from edu_doc_agent.dao.models import Document
from edu_doc_agent.dao.storage import LocalFileStorage

_NAMESPACES = ("documents", "findings", "changes")
_CHECKPOINT_COLUMNS = {
    "checkpoints": "checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata",
    "checkpoint_blobs": "checkpoint_ns, channel, version, type, blob",
    "checkpoint_writes": (
        "checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, blob"
    ),
}


def graph_thread_id(run_id: UUID, resume_seq: int, generation: int) -> str:
    # Slash is forbidden in session IDs. The workspace cannot collide with a legacy thread.
    return f"run/{run_id}/{resume_seq}/{generation}"


async def copy_workspace(db: AsyncSession, source: str, target: str) -> None:
    """Копирует опубликованное состояние один раз, включая данные прерванных узлов."""
    for table, columns in _CHECKPOINT_COLUMNS.items():
        await db.execute(
            text(
                f"INSERT INTO {table} (thread_id, {columns}) "
                f"SELECT :target, {columns} FROM {table} WHERE thread_id = :source"
            ),
            {"target": target, "source": source},
        )
    for namespace in _NAMESPACES:
        await db.execute(
            text(
                "INSERT INTO store (prefix, key, value, created_at, updated_at) "
                "SELECT :target_prefix, key, "
                "CASE WHEN :is_change THEN jsonb_set(value, '{session_id}', "
                "to_jsonb(CAST(:target AS text))) ELSE value END, created_at, updated_at "
                "FROM store WHERE prefix = :source_prefix"
            ),
            {
                "source_prefix": f"{namespace}.{source}",
                "target_prefix": f"{namespace}.{target}",
                "is_change": namespace == "changes",
                "target": target,
            },
        )


async def delete_workspace(
    db: AsyncSession, thread_id: str, storage: LocalFileStorage | None = None
) -> None:
    if storage is not None:
        prefix = storage.workspace_prefix(thread_id)
        registered = await db.scalars(
            select(Document.storage_key).where(Document.storage_key.startswith(prefix))
        )
        await storage.delete_workspace_files(thread_id, keep=set(registered))
    for table in _CHECKPOINT_COLUMNS:
        await db.execute(
            text(f"DELETE FROM {table} WHERE thread_id = :thread_id"), {"thread_id": thread_id}
        )
    await db.execute(
        text("DELETE FROM store WHERE prefix = ANY(:prefixes)"),
        {"prefixes": [f"{namespace}.{thread_id}" for namespace in _NAMESPACES]},
    )
