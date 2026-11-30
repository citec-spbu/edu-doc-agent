"""Репозиторий для управления историей сообщений диалога в PostgreSQL."""

from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import case, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from edu_doc_agent.dao.database import async_session_maker
from edu_doc_agent.dao.models import Message, Run

MessageRole = Literal["user", "assistant"]
_VALID_ROLES = frozenset({"user", "assistant"})


class MessageDAO:
    """Короткоживущие операции БД для сообщений сессии."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = async_session_maker,
    ) -> None:
        self._session_factory = session_factory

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
            .where(Message.session_id == session_id)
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
