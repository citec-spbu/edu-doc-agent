"""PostgreSQL-регрессии владения, идемпотентности и истории сообщений (#56)."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from edu_doc_agent.dao.messages import MessageDAO
from edu_doc_agent.dao.models import Message, Run, Session
from tests.integration.dao.support import Database

pytestmark = pytest.mark.integration
FIXED_TIME = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture
def message_sessions(migrated_database: Database) -> Iterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(migrated_database.url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        asyncio.run(engine.dispose())


async def seed_runs(sessions: async_sessionmaker[AsyncSession]) -> tuple[UUID, UUID, UUID]:
    """Два завершённых run сессии A и один сессии B, без активного слота."""
    run_a, run_a2, run_b = uuid4(), uuid4(), uuid4()
    async with sessions() as db:
        db.add_all([Session(id="session-a"), Session(id="session-b")])
        await db.flush()
        db.add_all(
            [
                Run(id=run_a, session_id="session-a", status="completed"),
                Run(id=run_a2, session_id="session-a", status="completed"),
                Run(id=run_b, session_id="session-b", status="completed"),
            ]
        )
        await db.commit()
    return run_a, run_a2, run_b


def test_first_insert_with_run_owner(message_sessions: async_sessionmaker[AsyncSession]) -> None:
    async def scenario() -> None:
        run_a, _, _ = await seed_runs(message_sessions)
        message_id = uuid4()
        message = await MessageDAO(message_sessions).create_message(
            session_id="session-a",
            run_id=run_a,
            role="user",
            content="Вопрос",
            sequence=0,
            message_id=message_id,
        )
        assert (message.id, message.session_id, message.run_id) == (
            message_id,
            "session-a",
            run_a,
        )
        assert (message.role, message.content, message.sequence) == ("user", "Вопрос", 0)
        # Независимое подключение подтверждает commit до возврата DAO.
        async with message_sessions() as db:
            stored = await db.get(Message, message_id)
            assert stored is not None
            assert (stored.session_id, stored.run_id, stored.content) == (
                "session-a",
                run_a,
                "Вопрос",
            )

    asyncio.run(scenario())


def test_wrong_run_owner_never_inserts(message_sessions: async_sessionmaker[AsyncSession]) -> None:
    async def scenario() -> None:
        run_a, _, _ = await seed_runs(message_sessions)
        dao = MessageDAO(message_sessions)
        with pytest.raises(ValueError):
            await dao.create_message(
                session_id="session-b",
                run_id=run_a,
                role="user",
                content="Чужой вопрос",
                sequence=0,
            )
        async with message_sessions() as db:
            assert await db.scalar(select(func.count()).select_from(Message)) == 0
        # Ошибка не оставляет транзакцию открытой и не мешает правильной записи.
        saved = await dao.create_message(
            session_id="session-a",
            run_id=run_a,
            role="user",
            content="Вопрос",
            sequence=0,
        )
        with pytest.raises(ValueError):
            await dao.create_message(
                session_id="session-b",
                run_id=run_a,
                role="user",
                content="Вопрос",
                sequence=0,
            )
        assert [m.id for m in await dao.list_by_session("session-a")] == [saved.id]
        assert await dao.list_by_session("session-b") == []

    asyncio.run(scenario())


def test_sequential_retries_and_unique_key_parts(
    message_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        run_a, run_a2, _ = await seed_runs(message_sessions)
        dao = MessageDAO(message_sessions)
        first_id = uuid4()
        for candidate_id in (first_id, uuid4(), uuid4()):
            saved = await dao.create_message(
                session_id="session-a",
                run_id=run_a,
                role="user",
                content="Вопрос",
                sequence=0,
                message_id=candidate_id,
            )
            assert (saved.id, saved.content) == (first_id, "Вопрос")
        await dao.create_message(
            session_id="session-a",
            run_id=run_a,
            role="assistant",
            content="Ответ",
            sequence=0,
        )
        await dao.create_message(
            session_id="session-a",
            run_id=run_a,
            role="user",
            content="Уточнение",
            sequence=1,
        )
        await dao.create_message(
            session_id="session-a",
            run_id=run_a2,
            role="user",
            content="Новый вопрос",
            sequence=0,
        )
        async with message_sessions() as db:
            rows = (await db.scalars(select(Message))).all()
            assert len(rows) == 4
            assert {(m.run_id, m.role, m.sequence, m.content) for m in rows} == {
                (run_a, "user", 0, "Вопрос"),
                (run_a, "assistant", 0, "Ответ"),
                (run_a, "user", 1, "Уточнение"),
                (run_a2, "user", 0, "Новый вопрос"),
            }

    asyncio.run(scenario())


def test_concurrent_retries_return_one_committed_message(
    message_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        run_a, _, _ = await seed_runs(message_sessions)
        dao = MessageDAO(message_sessions)
        start = asyncio.Event()
        candidate_ids = [uuid4() for _ in range(8)]

        async def write(message_id: UUID) -> Message:
            await start.wait()
            return await dao.create_message(
                session_id="session-a",
                run_id=run_a,
                role="assistant",
                content="Ответ",
                sequence=2,
                message_id=message_id,
            )

        tasks = [asyncio.create_task(write(candidate)) for candidate in candidate_ids]
        start.set()
        messages = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        assert len({message.id for message in messages}) == 1
        assert messages[0].id in candidate_ids
        assert {(m.session_id, m.run_id, m.role, m.sequence, m.content) for m in messages} == {
            ("session-a", run_a, "assistant", 2, "Ответ"),
        }
        async with message_sessions() as db:
            rows = (await db.scalars(select(Message))).all()
            assert [row.id for row in rows] == [messages[0].id]

    asyncio.run(scenario())


def test_history_orders_time_sequence_then_user_before_assistant(
    message_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        run_a, _, _ = await seed_runs(message_sessions)
        async with message_sessions() as db:
            db.add_all(
                [
                    Message(
                        id=UUID(int=1),
                        session_id="session-a",
                        run_id=run_a,
                        role="assistant",
                        sequence=1,
                        content="Ответ",
                        created_at=FIXED_TIME,
                    ),
                    Message(
                        id=UUID(int=2),
                        session_id="session-a",
                        run_id=run_a,
                        role="user",
                        sequence=1,
                        content="Вопрос",
                        created_at=FIXED_TIME,
                    ),
                    Message(
                        id=UUID(int=3),
                        session_id="session-a",
                        run_id=run_a,
                        role="assistant",
                        sequence=0,
                        content="Начало",
                        created_at=FIXED_TIME,
                    ),
                    Message(
                        id=UUID(int=4),
                        session_id="session-a",
                        run_id=run_a,
                        role="user",
                        sequence=9,
                        content="Раньше",
                        created_at=FIXED_TIME - timedelta(seconds=1),
                    ),
                    Message(
                        id=UUID(int=5),
                        session_id="session-a",
                        run_id=run_a,
                        role="user",
                        sequence=0,
                        content="Позже",
                        created_at=FIXED_TIME + timedelta(seconds=1),
                    ),
                ]
            )
            await db.commit()
        history = await MessageDAO(message_sessions).list_by_session("session-a")
        assert [message.id for message in history] == [
            UUID(int=4),
            UUID(int=3),
            UUID(int=2),
            UUID(int=1),
            UUID(int=5),
        ]

    asyncio.run(scenario())


def test_history_isolated_between_sessions(
    message_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        run_a, run_a2, run_b = await seed_runs(message_sessions)
        dao = MessageDAO(message_sessions)
        first = await dao.create_message(
            session_id="session-a",
            run_id=run_a,
            role="user",
            content="A",
            sequence=0,
        )
        second = await dao.create_message(
            session_id="session-b",
            run_id=run_b,
            role="assistant",
            content="B",
            sequence=0,
        )
        third = await dao.create_message(
            session_id="session-a",
            run_id=run_a2,
            role="assistant",
            content="A2",
            sequence=0,
        )
        assert [m.id for m in await dao.list_by_session("session-a")] == [first.id, third.id]
        assert [m.id for m in await dao.list_by_session("session-b")] == [second.id]
        assert await dao.list_by_session("absent-session") == []

    asyncio.run(scenario())


def test_message_content_uses_requested_session_run_role_and_sequence(
    message_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        run_a, run_a2, run_b = await seed_runs(message_sessions)
        async with message_sessions() as db:
            db.add_all(
                [
                    Message(
                        session_id="session-a",
                        run_id=run_a,
                        role="assistant",
                        sequence=0,
                        content="Первый",
                        created_at=FIXED_TIME + timedelta(seconds=1),
                    ),
                    Message(
                        session_id="session-a",
                        run_id=run_a,
                        role="assistant",
                        sequence=1,
                        content="Последний",
                        created_at=FIXED_TIME,
                    ),
                    Message(
                        session_id="session-a",
                        run_id=run_a,
                        role="user",
                        sequence=99,
                        content="Вопрос",
                        created_at=FIXED_TIME + timedelta(seconds=2),
                    ),
                    Message(
                        session_id="session-a",
                        run_id=run_a2,
                        role="assistant",
                        sequence=10,
                        content="Другой run",
                        created_at=FIXED_TIME + timedelta(seconds=3),
                    ),
                    Message(
                        session_id="session-b",
                        run_id=run_b,
                        role="assistant",
                        sequence=20,
                        content="Другая сессия",
                        created_at=FIXED_TIME + timedelta(seconds=4),
                    ),
                ]
            )
            await db.commit()
        dao = MessageDAO(message_sessions)
        get = dao.get_message_content
        assert (
            await get(session_id="session-a", run_id=run_a, role="assistant", sequence=1)
            == "Последний"
        )
        assert (
            await get(session_id="session-a", run_id=run_a2, role="assistant", sequence=10)
            == "Другой run"
        )
        assert (
            await get(session_id="session-b", run_id=run_b, role="assistant", sequence=20)
            == "Другая сессия"
        )
        assert await get(session_id="session-b", run_id=run_a, role="assistant", sequence=1) is None
        assert (
            await get(session_id="session-a", run_id=run_b, role="assistant", sequence=20) is None
        )
        assert (
            await get(session_id="session-a", run_id=uuid4(), role="assistant", sequence=1) is None
        )
        assert await get(session_id="session-a", run_id=run_a, role="user", sequence=99) == "Вопрос"

    asyncio.run(scenario())
