"""Независимые PostgreSQL-контракты регистрации выходных документов."""

import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from edu_doc_agent.api.dependencies import (
    get_document_dao,
    get_file_storage,
    get_message_dao,
    get_session_run_dao,
)
from edu_doc_agent.api.documents_router import router as documents_router
from edu_doc_agent.api.router import router as sessions_router
from edu_doc_agent.dao import LocalFileStorage, MessageDAO, SessionRunDAO
from edu_doc_agent.dao.documents import DocumentDAO
from edu_doc_agent.dao.models import Document, Run, Session
from tests.integration.dao.support import Database

pytestmark = pytest.mark.integration


@pytest.fixture
def output_storage(tmp_path):
    return LocalFileStorage(tmp_path / "output-storage")


@asynccontextmanager
async def output_client(sessions, storage, dao=None):
    application = FastAPI()
    application.include_router(documents_router)
    application.include_router(sessions_router)
    document_dao = dao if dao is not None else DocumentDAO(sessions)
    application.dependency_overrides[get_document_dao] = lambda: document_dao
    application.dependency_overrides[get_file_storage] = lambda: storage
    application.dependency_overrides[get_session_run_dao] = lambda: SessionRunDAO(sessions)
    application.dependency_overrides[get_message_dao] = lambda: MessageDAO(sessions)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture
def output_sessions(migrated_database: Database) -> Iterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(migrated_database.url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        asyncio.run(engine.dispose())


async def seed(sessions):
    run_id, source_id = uuid4(), uuid4()
    async with sessions() as db:
        db.add_all([Session(id="output-session"), Session(id="other-session")])
        await db.flush()
        db.add(Run(id=run_id, session_id="output-session", status="completed"))
        db.add(
            Document(
                id=source_id,
                session_id="output-session",
                filename="source.pdf",
                content_type="application/pdf",
                size_bytes=10,
                storage_key="synthetic/source.pdf",
                kind="input",
            )
        )
        await db.commit()
    return {
        "session_id": "output-session",
        "run_id": run_id,
        "filename": "protocol.pdf",
        "content_type": "application/pdf",
        "size_bytes": 123,
        "storage_key": "synthetic/protocol.pdf",
        "kind": "check_protocol",
        "doc_type": "report",
        "derived_from": source_id,
    }


async def snapshot(sessions, storage_key):
    async with sessions() as db:
        rows = (await db.scalars(select(Document).where(Document.storage_key == storage_key))).all()
        return [
            {column.name: getattr(row, column.name) for column in Document.__table__.columns}
            for row in rows
        ]


def test_first_registration_and_identical_repeats(output_sessions):
    async def scenario():
        args = await seed(output_sessions)
        dao = DocumentDAO(output_sessions)
        first = await dao.register_output_document(**args)
        before = await snapshot(output_sessions, args["storage_key"])
        assert len(before) == 1
        for field, value in args.items():
            assert getattr(first, field) == value
        assert not first.deletion_pending
        # Без doc_id каждый вызов вправе сгенерировать новый кандидат идентификатора.
        repeated = await dao.register_output_document(**args)
        explicit = await dao.register_output_document(**args, doc_id=first.id)
        assert repeated.id == explicit.id == first.id
        assert await snapshot(output_sessions, args["storage_key"]) == before
        assert (await dao.get_document(args["session_id"], first.id)).id == first.id

    asyncio.run(scenario())


@pytest.mark.parametrize("invalid_run", ["other-session", "missing"])
def test_wrong_run_ownership_leaves_no_document(output_sessions, invalid_run):
    async def scenario():
        args = await seed(output_sessions)
        if invalid_run == "other-session":
            args["session_id"] = "other-session"
        else:
            args["run_id"] = uuid4()
        with pytest.raises(ValueError, match="run.*session"):
            await DocumentDAO(output_sessions).register_output_document(**args)
        assert await snapshot(output_sessions, args["storage_key"]) == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("filename", "different.pdf"),
        ("content_type", "application/octet-stream"),
        ("size_bytes", 456),
        ("kind", "corrected_document"),
        ("doc_type", None),
        ("derived_from", None),
        ("doc_id", "new-id"),
    ],
)
def test_conflicting_metadata_preserves_original(output_sessions, field, value):
    async def scenario():
        args = await seed(output_sessions)
        dao = DocumentDAO(output_sessions)
        await dao.register_output_document(**args)
        before = await snapshot(output_sessions, args["storage_key"])
        changed = {**args, field: uuid4() if field == "doc_id" else value}
        with pytest.raises(ValueError, match="metadata conflict"):
            await dao.register_output_document(**changed)
        assert await snapshot(output_sessions, args["storage_key"]) == before

    asyncio.run(scenario())


def test_pending_deletion_cannot_be_registered_again(output_sessions):
    async def scenario():
        args = await seed(output_sessions)
        dao = DocumentDAO(output_sessions)
        first = await dao.register_output_document(**args)
        assert await dao.delete_document(args["session_id"], first.id) == args["storage_key"]
        before = await snapshot(output_sessions, args["storage_key"])
        assert before[0]["deletion_pending"] is True
        with pytest.raises(ValueError, match="deletion is pending"):
            await dao.register_output_document(**args)
        assert await snapshot(output_sessions, args["storage_key"]) == before
        assert await dao.get_document(args["session_id"], first.id) is None
        assert await dao.list_by_run(args["session_id"], args["run_id"]) == []

    asyncio.run(scenario())


class CommitGate:
    """Удерживает настоящую транзакцию победителя перед COMMIT."""

    def __init__(self, sessions):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.pid = None
        gate = self

        class PausedSession(AsyncSession):
            async def commit(self):
                await self.flush()
                gate.pid = await self.scalar(text("SELECT pg_backend_pid()"))
                gate.entered.set()
                await gate.release.wait()
                await super().commit()

        self.sessions = async_sessionmaker(
            sessions.kw["bind"], class_=PausedSession, expire_on_commit=False
        )

    async def wait_for_blocked(self, sessions):
        # Наблюдаем зависимость в PostgreSQL; порядок не определяется задержкой.
        async with sessions() as db, asyncio.timeout(5):
            while True:
                await db.rollback()
                blocked = await db.scalar(
                    text(
                        "SELECT EXISTS (SELECT FROM pg_stat_activity "
                        "WHERE :pid = ANY(pg_blocking_pids(pid)))"
                    ),
                    {"pid": self.pid},
                )
                if blocked:
                    return


def test_concurrent_identical_registrations_return_one_document(output_sessions):
    async def scenario():
        args = await seed(output_sessions)
        gate = CommitGate(output_sessions)
        first = asyncio.create_task(DocumentDAO(gate.sessions).register_output_document(**args))
        tasks = [first]
        try:
            await asyncio.wait_for(gate.entered.wait(), 5)
            second = asyncio.create_task(
                DocumentDAO(output_sessions).register_output_document(**args)
            )
            tasks.append(second)
            await gate.wait_for_blocked(output_sessions)
            gate.release.set()
            documents = await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert documents[0].id == documents[1].id
            rows = await snapshot(output_sessions, args["storage_key"])
            assert len(rows) == 1
            assert rows[0]["id"] == documents[0].id
        finally:
            gate.release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("winner", ["registration", "deletion"])
def test_registration_and_delete_serialize_without_reviving_document(output_sessions, winner):
    async def scenario():
        args = await seed(output_sessions)
        dao = DocumentDAO(output_sessions)
        original = await dao.register_output_document(**args)
        gate = CommitGate(output_sessions)
        gated_dao = DocumentDAO(gate.sessions)
        if winner == "registration":
            leading = gated_dao.register_output_document(**args)
            following = dao.delete_document(args["session_id"], original.id)
        else:
            leading = gated_dao.delete_document(args["session_id"], original.id)
            following = dao.register_output_document(**args)
        tasks = [asyncio.create_task(leading)]
        try:
            await asyncio.wait_for(gate.entered.wait(), 5)
            tasks.append(asyncio.create_task(following))
            await gate.wait_for_blocked(output_sessions)
            gate.release.set()
            if winner == "registration":
                registered, key = await asyncio.wait_for(asyncio.gather(*tasks), 5)
                assert registered.id == original.id
                assert key == args["storage_key"]
            else:
                assert await asyncio.wait_for(tasks[0], 5) == args["storage_key"]
                with pytest.raises(ValueError, match="deletion is pending"):
                    await asyncio.wait_for(tasks[1], 5)
            rows = await snapshot(output_sessions, args["storage_key"])
            assert len(rows) == 1
            assert rows[0]["id"] == original.id
            assert rows[0]["deletion_pending"] is True
            assert await dao.get_document(args["session_id"], original.id) is None
        finally:
            gate.release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if len(tasks) == 1:
                following.close()

    asyncio.run(scenario())


async def stored_output(sessions, storage):
    args = await seed(sessions)
    identifier = uuid4()
    content = b"%PDF-1.4 synthetic output\n"
    args["storage_key"] = await storage.save(
        session_id=args["session_id"],
        doc_id=str(identifier),
        filename=args["filename"],
        content=content,
    )
    args["size_bytes"] = len(content)
    doc = await DocumentDAO(sessions).register_output_document(**args, doc_id=identifier)
    return args, doc


async def assert_deleted_output(client, sessions, storage, args, identifier):
    base = f"/api/v1/sessions/{args['session_id']}"
    assert await snapshot(sessions, args["storage_key"]) == []
    assert not await storage.exists(args["storage_key"])
    listing = await client.get(f"{base}/documents")
    assert listing.status_code == 200
    assert str(identifier) not in {item["id"] for item in listing.json()["items"]}
    download = await client.get(f"{base}/documents/{identifier}")
    assert download.status_code == 404
    run = await client.get(f"{base}/runs/{args['run_id']}")
    assert run.status_code == 200
    assert run.json()["files"] == []


def test_http_physical_delete_commit_cannot_be_undone_by_waiting_registration(
    output_sessions, output_storage
):
    async def scenario():
        args, original = await stored_output(output_sessions, output_storage)
        gate = CommitGate(output_sessions)

        class CleanupGateDAO(DocumentDAO):
            async def complete_document_deletion(self, session_id, doc_id, *, storage_key):
                await DocumentDAO(gate.sessions).complete_document_deletion(
                    session_id, doc_id, storage_key=storage_key
                )

        async with output_client(
            output_sessions, output_storage, CleanupGateDAO(output_sessions)
        ) as client:
            base = f"/api/v1/sessions/{args['session_id']}/documents/{original.id}"
            # Сначала проверяем реальный файл через публичное скачивание.
            assert (await client.get(base)).status_code == 200
            deleting = asyncio.create_task(client.delete(base))
            tasks = [deleting]
            try:
                await asyncio.wait_for(gate.entered.wait(), 5)
                assert not await output_storage.exists(args["storage_key"])
                assert not deleting.done()
                registering = asyncio.create_task(
                    DocumentDAO(output_sessions).register_output_document(**args)
                )
                tasks.append(registering)
                await gate.wait_for_blocked(output_sessions)
                gate.release.set()
                response = await asyncio.wait_for(deleting, 5)
                assert response.status_code == 204, response.text
                with pytest.raises(ValueError, match="deletion"):
                    await asyncio.wait_for(registering, 5)
                await assert_deleted_output(
                    client, output_sessions, output_storage, args, original.id
                )
            finally:
                gate.release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_completed_http_delete_rejects_late_repeats_in_new_dao(output_sessions, output_storage):
    async def scenario():
        args, original = await stored_output(output_sessions, output_storage)
        async with output_client(output_sessions, output_storage) as client:
            response = await client.delete(
                f"/api/v1/sessions/{args['session_id']}/documents/{original.id}"
            )
            assert response.status_code == 204, response.text

        # Новые DAO, приложение и соединения: защита не зависит от памяти удалявшего API.
        async with output_client(output_sessions, output_storage) as client:
            for identity in ({}, {"doc_id": original.id}, {"doc_id": uuid4()}):
                with pytest.raises(ValueError, match="deletion"):
                    await DocumentDAO(output_sessions).register_output_document(**args, **identity)
            # Нельзя переиспользовать и исходный ID с новым ключом.
            with pytest.raises(ValueError, match="deletion"):
                await DocumentDAO(output_sessions).register_output_document(
                    **{**args, "storage_key": "synthetic/different-key.pdf"}, doc_id=original.id
                )
            await assert_deleted_output(client, output_sessions, output_storage, args, original.id)
            # Завершённый run по-прежнему может получить другой артефакт.
            new_key = await output_storage.save(
                session_id=args["session_id"],
                doc_id=str(uuid4()),
                filename=args["filename"],
                content=b"synthetic new output",
            )
            new_args = {**args, "storage_key": new_key, "size_bytes": len(b"synthetic new output")}
            fresh = await DocumentDAO(output_sessions).register_output_document(**new_args)
            assert fresh.id != original.id
            assert fresh.storage_key == new_args["storage_key"]

    asyncio.run(scenario())
