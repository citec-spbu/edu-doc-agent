"""Репозиторий для управления историей сообщений диалога в PostgreSQL."""

import hashlib
import json
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import case, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import func

from edu_doc_agent.dao.chat_state import (
    SubmissionConflictError,
    get_submission,
    lock_session,
)
from edu_doc_agent.dao.database import async_session_maker
from edu_doc_agent.dao.models import Message, Run, Session

MessageRole = Literal["user", "assistant"]
_VALID_ROLES = frozenset({"user", "assistant"})
_CLIENT_UPLOAD_OUTCOMES = frozenset({"unknown", "rejected", "skipped"})


def _normalize_attachments(attachments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Фиксирует JSON-форму и оставляет подтверждения документов серверу."""
    normalized: list[dict[str, Any]] = []
    attachment_ids: set[str] = set()
    upload_ids: set[str] = set()
    for attachment in attachments:
        attachment_id = str(attachment["attachment_id"])
        kind = attachment["kind"]
        if attachment_id in attachment_ids or kind not in ("file", "zip"):
            raise SubmissionConflictError("Invalid attachment identifier or kind")
        attachment_ids.add(attachment_id)
        items = []
        for item in attachment["items"]:
            upload_id = str(item["upload_id"])
            outcome = item["status"]
            if (
                upload_id in upload_ids
                or outcome not in _CLIENT_UPLOAD_OUTCOMES
                or (kind == "file" and outcome == "skipped")
            ):
                raise SubmissionConflictError("Invalid upload identifier or outcome")
            upload_ids.add(upload_id)
            items.append(
                {
                    "upload_id": upload_id,
                    "filename": item["filename"],
                    "status": outcome,
                    "detail": item.get("detail"),
                }
            )
        if kind == "file" and len(items) != 1:
            raise SubmissionConflictError("A file attachment must have one upload item")
        normalized.append(
            {
                "attachment_id": attachment_id,
                "filename": attachment["filename"],
                "kind": kind,
                "items": items,
            }
        )
    return normalized


def _merge_attachments(
    existing: list[dict[str, Any]], additions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    stored = {entry["attachment_id"]: entry for entry in existing}
    upload_owners = {
        item["upload_id"]: entry["attachment_id"] for entry in existing for item in entry["items"]
    }
    for addition in additions:
        attachment_id = addition["attachment_id"]
        current = stored.get(attachment_id)
        if current is not None and any(
            current[field] != addition[field] for field in ("filename", "kind")
        ):
            raise SubmissionConflictError("Attachment metadata conflict")
        items = {item["upload_id"]: item for item in current["items"]} if current else {}
        for item in addition["items"]:
            upload_id = item["upload_id"]
            if upload_owners.get(upload_id, attachment_id) != attachment_id:
                raise SubmissionConflictError("Upload belongs to another attachment")
            old = items.get(upload_id)
            if old is not None and old["filename"] != item["filename"]:
                raise SubmissionConflictError("Upload filename conflict")
            if old is None or old["status"] != "uploaded":
                items[upload_id] = item
        if addition["kind"] == "file" and len(items) != 1:
            raise SubmissionConflictError("A file attachment cannot change its upload identifier")
        stored[attachment_id] = {**addition, "items": list(items.values())}
    return list(stored.values())


class MessageDAO:
    """Короткоживущие операции БД для сообщений сессии."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = async_session_maker,
    ) -> None:
        self._session_factory = session_factory

    async def create_submission(
        self,
        *,
        session_id: str,
        message_id: UUID,
        content: str,
        attachments: list[dict[str, Any]],
    ) -> Message:
        """Сохраняет отправку до загрузки файлов и возвращает актуальный результат повтора."""
        normalized = _normalize_attachments(attachments)
        if not content.strip() and not normalized:
            raise SubmissionConflictError("A submission needs text or attachments")
        payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        async with self._session_factory() as db:
            await lock_session(db, session_id)
            await db.execute(
                pg_insert(Message)
                .values(
                    id=message_id,
                    session_id=session_id,
                    role="user",
                    content=content,
                    sequence=0,
                    attachments=normalized,
                    submission_fingerprint=fingerprint,
                    created_at=func.clock_timestamp(),
                )
                .on_conflict_do_nothing(index_elements=[Message.id])
            )
            message = await get_submission(db, session_id, message_id)
            if message.content != content or message.submission_fingerprint != fingerprint:
                raise SubmissionConflictError("Submission conflicts with an earlier request")
            await db.commit()
            return message

    async def add_attachments(
        self,
        *,
        session_id: str,
        message_id: UUID,
        attachments: list[dict[str, Any]],
    ) -> Message:
        """Дополняет отправку без изменения порядка и подтверждённых результатов."""
        additions = _normalize_attachments(attachments)
        async with self._session_factory() as db:
            await lock_session(db, session_id)
            message = await get_submission(db, session_id, message_id)
            merged = _merge_attachments(message.attachments, additions)
            if merged != message.attachments:
                if message.run_id is not None:
                    raise SubmissionConflictError("Submission processing has already started")
                message.attachments = merged
            await db.commit()
            return message

    async def create_message(
        self,
        *,
        session_id: str,
        run_id: UUID,
        role: MessageRole,
        content: str,
        sequence: int,
        message_id: UUID | None = None,
    ) -> Message:
        """Идемпотентно сохраняет сообщение по уникальному ключу (run_id, role, sequence).

        Повторный вызов с тем же ключом не создаёт дубль и возвращает существующую запись.
        Если run отсутствует или принадлежит другой сессии, бросает ValueError.
        """
        if role not in _VALID_ROLES:
            raise ValueError(f"Unsupported message role: {role!r}")
        if sequence < 0:
            raise ValueError("Message sequence must be non-negative")

        msg_id = message_id or uuid4()
        async with self._session_factory() as db:
            await lock_session(db, session_id)
            owner = await db.scalar(
                select(Run.session_id).where(Run.id == run_id).with_for_update(read=True)
            )
            if owner != session_id:
                raise ValueError(f"Run {run_id} does not belong to session {session_id!r}")
            stmt = (
                pg_insert(Message)
                .values(
                    id=msg_id,
                    session_id=session_id,
                    run_id=run_id,
                    role=role,
                    content=content,
                    sequence=sequence,
                )
                .on_conflict_do_nothing(
                    index_elements=[Message.run_id, Message.role, Message.sequence]
                )
            )
            await db.execute(stmt)
            existing = await db.scalar(
                select(Message).where(
                    Message.run_id == run_id,
                    Message.role == role,
                    Message.sequence == sequence,
                )
            )
            if existing is None:
                await db.rollback()
                raise RuntimeError("Failed to persist message")
            if existing.session_id != session_id:
                await db.rollback()
                raise ValueError(
                    f"Message key (run_id={run_id}, role={role}, sequence={sequence}) "
                    "belongs to another session"
                )
            await db.commit()
            return existing

    async def list_by_session(self, session_id: str) -> list[Message]:
        """Возвращает всю историю сообщений сессии в хронологическом порядке."""
        role_order = case((Message.role == "user", 0), else_=1)
        stmt = (
            select(Message)
            .join(Session, Session.id == Message.session_id)
            .where(Message.session_id == session_id, Session.status != "deleted")
            .order_by(
                Message.created_at.asc(),
                Message.sequence.asc(),
                role_order.asc(),
                Message.id.asc(),
            )
        )

        async with self._session_factory() as db:
            result = await db.execute(stmt)
            return list(result.scalars().all())

    async def get_message_content(
        self,
        *,
        session_id: str,
        run_id: UUID,
        role: MessageRole,
        sequence: int,
    ) -> str | None:
        """Возвращает текст сообщения для конкретного шага запуска (run_id, role, sequence)."""
        if role not in _VALID_ROLES:
            raise ValueError(f"Unsupported message role: {role!r}")
        if sequence < 0:
            raise ValueError("Message sequence must be non-negative")

        async with self._session_factory() as db:
            stmt = select(Message.content).where(
                Message.session_id == session_id,
                Message.run_id == run_id,
                Message.role == role,
                Message.sequence == sequence,
            )
            return await db.scalar(stmt)
