"""Issue #58: настоящий PostgreSQL, публичный HTTP и независимые ожидания."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from edu_doc_agent.api.dependencies import (
    get_arq_pool,
    get_document_dao,
    get_message_dao,
    get_session_run_dao,
)
from edu_doc_agent.api.router import router
from edu_doc_agent.dao.documents import DocumentDAO
from edu_doc_agent.dao.messages import MessageDAO
from edu_doc_agent.dao.models import Document, Message, Run, Session
from edu_doc_agent.dao.repositories import SessionRunDAO

pytestmark = pytest.mark.integration
BASE = "/api/v1/sessions"
T0 = datetime(2026, 11, 1, tzinfo=UTC)
R1 = UUID(int=101)
R2 = UUID(int=102)
R3 = UUID(int=103)
D1 = UUID(int=201)
D2 = UUID(int=202)
D3 = UUID(int=203)
D4 = UUID(int=204)
M1 = UUID(int=301)
M2 = UUID(int=302)
M3 = UUID(int=303)
M4 = UUID(int=304)


def at(day):
    return T0 + timedelta(days=day)


def iso(day):
    return at(day).isoformat().replace("+00:00", "Z")


@pytest.fixture
def pg_sessions(migrated_database):
    engine = create_async_engine(migrated_database.url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False), engine
    finally:
        asyncio.run(engine.dispose())


def api(sessions):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_run_dao] = lambda: SessionRunDAO(sessions)
    app.dependency_overrides[get_document_dao] = lambda: DocumentDAO(sessions)
    app.dependency_overrides[get_message_dao] = lambda: MessageDAO(sessions)

    def forbidden_redis():
        pytest.fail("Reads and session metadata operations must not depend on Redis")

    app.dependency_overrides[get_arq_pool] = forbidden_redis
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def metadata(identifier, *, status="active", day=0, title=None, description=None):
    return {
        "session_id": identifier,
        "status": status,
        "pinned": False,
        "title": title,
        "description": description,
        "created_at": iso(0),
        "updated_at": iso(day),
    }


def public_doc(identifier, *, run=None, kind="input", day=1, source=None):
    return {
        "id": str(identifier),
        "session_id": "project",
        "run_id": str(run) if run else None,
        "kind": kind,
        "filename": f"synthetic-{identifier.int}.pdf",
        "content_type": "application/pdf",
        "size_bytes": 12,
        "doc_type": None,
        "derived_from": str(source) if source else None,
        "created_at": iso(day),
    }


def document(identifier, *, run=None, kind="input", day=1, pending=False, source=None):
    return Document(
        id=identifier,
        session_id="project",
        run_id=run,
        kind=kind,
        filename=f"synthetic-{identifier.int}.pdf",
        content_type="application/pdf",
        size_bytes=12,
        storage_key=f"private/synthetic/{identifier}",
        deletion_pending=pending,
        derived_from=source,
        registration_derived_from=source,
        created_at=at(day),
    )


async def seed_dialog(sessions, status):
    async with sessions() as db:
        db.add_all(
            [
                Session(
                    id="project",
                    status="active",
                    title="Проект",
                    description="Описание",
                    created_at=at(0),
                    updated_at=at(0),
                ),
                Session(id="other", status="active", created_at=at(0), updated_at=at(0)),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Run(
                    id=R1,
                    session_id="project",
                    status="failed",
                    error_message="Старая ошибка",
                    created_at=at(1),
                    updated_at=at(2),
                ),
                Run(
                    id=R2,
                    session_id="project",
                    status=status,
                    resume_seq=1 if status == "completed" else 0,
                    created_at=at(3),
                    updated_at=at(8),
                    pending_question={
                        "type": "clarification",
                        "question": "Какой план?",
                        "options": ["2025", "2026"],
                        "change_id": None,
                    },
                    error_message="Не показывать вне failed",
                ),
                Run(
                    id=R3,
                    session_id="other",
                    status="completed",
                    created_at=at(1),
                    updated_at=at(2),
                ),
            ]
        )
        await db.flush()
        # Вставлены не по времени; чужое сообщение позднее всех не попадает в снимок/reply.
        db.add_all(
            [
                Message(
                    id=M3,
                    session_id="project",
                    run_id=R2,
                    role="assistant",
                    content="Итоговый ответ",
                    sequence=1,
                    created_at=at(7),
                ),
                Message(
                    id=M1,
                    session_id="project",
                    run_id=R2,
                    role="user",
                    content="Проверить пакет",
                    sequence=0,
                    created_at=at(4),
                ),
                Message(
                    id=M2,
                    session_id="project",
                    run_id=R2,
                    role="assistant",
                    content="Промежуточный ответ",
                    sequence=0,
                    created_at=at(5),
                ),
                Message(
                    id=M4,
                    session_id="other",
                    run_id=R3,
                    role="assistant",
                    content="Чужой ответ",
                    sequence=9,
                    created_at=at(9),
                ),
                document(D1, day=1),
            ]
        )
        await db.flush()
        db.add_all(
            [
                document(D2, run=R2, kind="check_protocol", day=6),
                document(D3, run=R2, kind="corrected_document", day=7, source=D1),
                document(D4, run=R2, kind="check_protocol", day=6, pending=True),
            ]
        )
        await db.commit()


def test_create_patch_persistence_and_conflict(pg_sessions):
    sessions, _ = pg_sessions

    async def scenario():
        async with api(sessions) as client:
            generated = await client.post(BASE)
            assert generated.status_code == 201
            generated_body = generated.json()
            UUID(generated_body["session_id"])
            assert generated_body["status"] == "active"
            assert generated_body["title"] is None and generated_body["description"] is None
            response = await client.post(
                BASE,
                json={
                    "session_id": "explicit",
                    "title": "  Проект  ",
                    "description": "  Описание  ",
                },
            )
            assert response.status_code == 201
            body = response.json()
            assert (body["session_id"], body["title"], body["description"], body["status"]) == (
                "explicit",
                "Проект",
                "Описание",
                "active",
            )
            # Независимая сессия подтверждает COMMIT обоих POST.
            async with sessions() as db:
                saved = await db.get(Session, "explicit")
                assert (saved.title, saved.description, saved.status) == (
                    "Проект",
                    "Описание",
                    "active",
                )
                assert await db.get(Session, generated_body["session_id"]) is not None
            assert (await client.post(BASE, json={"session_id": "explicit"})).status_code == 409
            for patch, expected in [
                ({"title": "  Новый  "}, ("Новый", "Описание")),
                ({"description": "Другое"}, ("Новый", "Другое")),
                ({}, ("Новый", "Другое")),
                ({"title": None}, (None, "Другое")),
                ({"title": "я" * 255, "description": None}, ("я" * 255, None)),
                ({"description": "  "}, ("я" * 255, None)),
            ]:
                updated = await client.patch(f"{BASE}/explicit", json=patch)
                assert updated.status_code == 200
                assert (updated.json()["title"], updated.json()["description"]) == expected
                assert updated.json()["created_at"] == body["created_at"]
                assert updated.json()["status"] == "active"
                async with sessions() as db:
                    saved = await db.get(Session, "explicit")
                    assert (saved.title, saved.description) == expected
            for invalid in ("", " \t ", "я" * 256):
                assert (
                    await client.patch(f"{BASE}/explicit", json={"title": invalid})
                ).status_code == 422
            assert (await client.patch(f"{BASE}/missing", json={"title": "New"})).status_code == 404
            async with sessions() as db:
                saved = await db.get(Session, "explicit")
                assert (saved.title, saved.description) == ("я" * 255, None)
                assert await db.get(Session, "missing") is None

    asyncio.run(scenario())


def test_empty_listing_snapshot_and_missing_without_redis(pg_sessions):
    sessions, _ = pg_sessions

    async def scenario():
        async with api(sessions) as client:
            assert (await client.get(BASE)).json() == {"items": []}
            assert (await client.get(f"{BASE}/missing")).status_code == 404
            async with sessions() as db:
                db.add(Session(id="empty", status="active", created_at=at(0), updated_at=at(0)))
                await db.commit()
            response = await client.get(f"{BASE}/empty")
            assert response.status_code == 200
            assert response.json() == {
                **metadata("empty"),
                "active_run": None,
                "last_run": None,
                "messages": [],
                "documents": [],
            }
            assert (await client.get(BASE)).json() == {
                "items": [
                    {
                        **metadata("empty"),
                        "last_run_status": None,
                        "documents_count": 0,
                        "last_message_at": None,
                    },
                ]
            }

    asyncio.run(scenario())


@pytest.mark.parametrize("status", ["waiting_for_input", "completed", "failed"])
def test_snapshot_nested_run_matches_standalone_and_has_only_public_fields(pg_sessions, status):
    sessions, _ = pg_sessions

    async def scenario():
        await seed_dialog(sessions, status)
        async with api(sessions) as client:
            response = await client.get(f"{BASE}/project")
            assert response.status_code == 200
            run_response = await client.get(f"{BASE}/project/runs/{R2}")
            assert run_response.status_code == 200
            files = [
                public_doc(D2, run=R2, kind="check_protocol", day=6),
                public_doc(D3, run=R2, kind="corrected_document", day=7, source=D1),
            ]
            expected_run = {
                "run_id": str(R2),
                "session_id": "project",
                "status": status,
                "created_at": iso(3),
                "updated_at": iso(8),
                "files": files,
                "question": {
                    "question_id": str(uuid5(R2, "0")),
                    "type": "clarification",
                    "question": "Какой план?",
                    "options": ["2025", "2026"],
                    "change_id": None,
                }
                if status == "waiting_for_input"
                else None,
                "reply": "Итоговый ответ" if status == "completed" else None,
                "error_message": "Не показывать вне failed" if status == "failed" else None,
                "cancel_requested_at": None,
            }
            assert run_response.json() == expected_run
            assert response.json() == {
                **metadata("project", day=8, title="Проект", description="Описание"),
                "active_run": expected_run if status == "waiting_for_input" else None,
                "last_run": None if status == "waiting_for_input" else expected_run,
                "documents": [public_doc(D1), *files],
                "messages": [
                    {
                        "id": str(M1),
                        "session_id": "project",
                        "run_id": str(R2),
                        "role": "user",
                        "content": "Проверить пакет",
                        "sequence": 0,
                        "created_at": iso(4),
                        "attachments": [],
                    },
                    {
                        "id": str(M2),
                        "session_id": "project",
                        "run_id": str(R2),
                        "role": "assistant",
                        "content": "Промежуточный ответ",
                        "sequence": 0,
                        "created_at": iso(5),
                        "attachments": [],
                    },
                    {
                        "id": str(M3),
                        "session_id": "project",
                        "run_id": str(R2),
                        "role": "assistant",
                        "content": "Итоговый ответ",
                        "sequence": 1,
                        "created_at": iso(7),
                        "attachments": [],
                    },
                ],
            }
            assert "private/" not in response.text and "storage_key" not in response.text

    asyncio.run(scenario())


def test_listing_filters_pagination_active_priority_and_document_count(pg_sessions):
    sessions, _ = pg_sessions

    async def scenario():
        async with sessions() as db:
            db.add_all(
                [
                    Session(id="project", status="active", created_at=at(0), updated_at=at(0)),
                    Session(id="empty", status="active", created_at=at(0), updated_at=at(1)),
                    Session(id="archive", status="archived", created_at=at(0), updated_at=at(9)),
                    Session(id="terminal", status="active", created_at=at(0), updated_at=at(2)),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    Run(
                        id=R1,
                        session_id="project",
                        status="waiting_for_input",
                        created_at=at(2),
                        updated_at=at(6),
                    ),
                    Run(
                        id=R2,
                        session_id="project",
                        status="completed",
                        created_at=at(1),
                        updated_at=at(5),
                    ),
                    Run(
                        id=R3,
                        session_id="terminal",
                        status="failed",
                        created_at=at(3),
                        updated_at=at(4),
                    ),
                    document(D1, day=1),
                    document(D2, day=2, pending=True),
                ]
            )
            await db.commit()
        project = {
            **metadata("project", day=6),
            "last_run_status": "waiting_for_input",
            "documents_count": 1,
            "last_message_at": None,
        }
        terminal = {
            **metadata("terminal", day=4),
            "last_run_status": "failed",
            "documents_count": 0,
            "last_message_at": None,
        }
        empty = {
            **metadata("empty", day=1),
            "last_run_status": None,
            "documents_count": 0,
            "last_message_at": None,
        }
        archive = {
            **metadata("archive", status="archived", day=9),
            "last_run_status": None,
            "documents_count": 0,
            "last_message_at": None,
        }
        async with api(sessions) as client:
            assert (await client.get(BASE)).json() == {"items": [project, terminal, empty]}
            assert (await client.get(BASE + "?status=archived")).json() == {"items": [archive]}
            assert (await client.get(BASE + "?status=all")).json() == {
                "items": [archive, project, terminal, empty]
            }
            assert (await client.get(BASE + "?status=all&limit=2&offset=1")).json() == {
                "items": [project, terminal]
            }
            assert (await client.get(BASE + "?offset=4")).json() == {"items": []}

    asyncio.run(scenario())


def test_listing_has_constant_query_count_and_read_only_transaction(pg_sessions):
    sessions, engine = pg_sessions

    async def scenario():
        statements = []
        modes = []

        def observe(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
            if statement.lstrip().upper().startswith("SELECT"):
                # DBAPI cursor выполняет отдельное наблюдение в том же реальном соединении.
                with conn.connection.cursor() as probe:
                    probe.execute("SHOW transaction_read_only")
                    modes.append(probe.fetchone()[0])

        async with sessions() as db:
            db.add(Session(id="one", created_at=at(0), updated_at=at(0)))
            await db.commit()
        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            assert len(await SessionRunDAO(sessions).list_sessions()) == 1
            small = len(statements)
            assert sum(s.lstrip().upper().startswith("SELECT") for s in statements) == 1
            assert modes == ["on"]
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
        async with sessions() as db:
            db.add_all(
                [Session(id=f"many-{i}", created_at=at(0), updated_at=at(0)) for i in range(25)]
            )
            await db.commit()
        statements.clear()
        modes.clear()
        event.listen(engine.sync_engine, "before_cursor_execute", observe)
        try:
            assert len(await SessionRunDAO(sessions).list_sessions()) == 26
            assert len(statements) == small
            assert sum(s.lstrip().upper().startswith("SELECT") for s in statements) == 1
            assert modes == ["on"]
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)

    asyncio.run(scenario())


def test_snapshot_is_consistent_during_independent_committed_write(pg_sessions):
    sessions, engine = pg_sessions

    async def scenario():
        read_session = asyncio.Event()
        writer_committed = asyncio.Event()
        observed = []

        class BarrierSession(AsyncSession):
            async def scalar(self, statement, *args, **kwargs):
                result = await super().scalar(statement, *args, **kwargs)
                if isinstance(result, Session):
                    observed.append(
                        (
                            await super().scalar(text("SHOW transaction_isolation")),
                            await super().scalar(text("SHOW transaction_read_only")),
                            await super().scalar(text("SELECT pg_backend_pid()")),
                        )
                    )
                    read_session.set()
                    await writer_committed.wait()
                return result

        async with sessions() as db:
            db.add(Session(id="project", title="Before", created_at=at(0), updated_at=at(0)))
            await db.flush()
            db.add(
                Run(
                    id=R1,
                    session_id="project",
                    status="running",
                    created_at=at(1),
                    updated_at=at(1),
                )
            )
            await db.commit()
        barrier_factory = async_sessionmaker(engine, class_=BarrierSession, expire_on_commit=False)
        reader = asyncio.create_task(SessionRunDAO(barrier_factory).get_session_snapshot("project"))
        try:
            async with asyncio.timeout(10):
                await read_session.wait()
                async with sessions() as writer:
                    writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
                    await writer.execute(
                        update(Session)
                        .where(Session.id == "project")
                        .values(title="After", updated_at=at(4))
                    )
                    await writer.execute(
                        update(Run).where(Run.id == R1).values(status="completed", updated_at=at(4))
                    )
                    writer.add(
                        Message(
                            id=M1,
                            session_id="project",
                            run_id=R1,
                            role="assistant",
                            content="Committed answer",
                            sequence=0,
                            created_at=at(3),
                        )
                    )
                    writer.add(document(D1, run=R1, kind="check_protocol", day=3))
                    await writer.commit()
                writer_committed.set()
                snapshot = await reader
            assert observed[0][:2] == ("repeatable read", "on")
            assert observed[0][2] != writer_pid
            assert snapshot.session.title == "Before"
            assert snapshot.updated_at == at(1)
            assert snapshot.active_run.id == R1 and snapshot.active_run.status == "running"
            assert snapshot.last_run is None
            assert snapshot.messages == [] and snapshot.documents == []
            # Следующая короткая транзакция видит целиком уже зафиксированное состояние.
            current = await SessionRunDAO(sessions).get_session_snapshot("project")
            assert current.session.title == "After" and current.updated_at == at(4)
            assert current.active_run is None and current.last_run.status == "completed"
            assert [m.content for m in current.messages] == ["Committed answer"]
            assert [d.id for d in current.documents] == [D1]
        finally:
            writer_committed.set()
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(scenario())
