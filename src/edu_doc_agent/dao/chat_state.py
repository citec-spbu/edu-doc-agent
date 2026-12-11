"""Общие блокировки и ошибки операций с чатами и отправками."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edu_doc_agent.dao.models import Message, Session


class SessionUnavailableError(Exception):
    """Чат отсутствует или удалён."""


class SessionReadOnlyError(Exception):
    """Архивный чат доступен только для чтения."""


class SubmissionNotFoundError(Exception):
    """Сообщение или идентификатор загрузки отсутствует в указанном чате."""


class SubmissionConflictError(Exception):
    """Содержимое повтора конфликтует с сохранённой отправкой или её состоянием."""


async def lock_session(
    db: AsyncSession,
    session_id: str,
    *,
    allow_archived: bool = False,
    create: bool = False,
) -> Session:
    """Сверяет доступность под общей блокировкой всех операций записи чата."""
    if create:
        await db.execute(
            pg_insert(Session)
            .values(id=session_id)
            .on_conflict_do_nothing(index_elements=[Session.id])
        )
    session = await db.scalar(select(Session).where(Session.id == session_id).with_for_update())
    if session is None or session.status == "deleted":
        raise SessionUnavailableError(session_id)
    if session.status == "archived" and not allow_archived:
        raise SessionReadOnlyError(session_id)
    return session


async def get_submission(db: AsyncSession, session_id: str, message_id: UUID) -> Message:
    """Читает пользовательскую отправку после блокировки строки чата."""
    message = await db.scalar(
        select(Message).where(
            Message.id == message_id,
            Message.session_id == session_id,
            Message.submission_fingerprint.is_not(None),
        )
    )
    if message is None:
        raise SubmissionNotFoundError(str(message_id))
    return message
