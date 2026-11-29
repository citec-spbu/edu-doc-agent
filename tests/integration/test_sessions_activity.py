"""Пользовательский контракт активности обоих GET Sessions API (PR #61, модуль A)."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.sql import func

from edu_doc_agent.api.dependencies import get_session_run_dao
from edu_doc_agent.api.router import router
from edu_doc_agent.dao.documents import DocumentDAO
from edu_doc_agent.dao.messages import MessageDAO
from edu_doc_agent.dao.models import Document, Message, Run, Session
from edu_doc_agent.dao.repositories import SessionRunDAO
from tests.integration.dao.support import Database

pytestmark = pytest.mark.integration
BASE = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def activity_sessions(migrated_database: Database) -> Iterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(migrated_database.url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        asyncio.run(engine.dispose())


def activity_client(sessions: async_sessionmaker[AsyncSession]) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_run_dao] = lambda: SessionRunDAO(sessions)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def read_activity(api: httpx.AsyncClient, session_id: str) -> tuple[datetime, dict, dict]:
    listing = await api.get("/api/v1/sessions")
    snapshot = await api.get(f"/api/v1/sessions/{session_id}")
    assert listing.status_code == snapshot.status_code == 200
    item = next(row for row in listing.json()["items"] if row["session_id"] == session_id)
    detail = snapshot.json()
    assert timestamp(item["updated_at"]) == timestamp(detail["updated_at"])
    return timestamp(item["updated_at"]), item, detail


def test_new_message_sets_activity_and_session_order(activity_sessions) -> None:
    async def scenario() -> None:
        run_id = uuid4()
        async with activity_sessions() as db:
            db.add_all(
                [
                    Session(id="dialog", created_at=BASE, updated_at=BASE),
                    Session(id="other", created_at=BASE, updated_at=BASE + timedelta(days=2)),
                    Session(id="oldest", created_at=BASE, updated_at=BASE),
                ]
            )
            await db.flush()
            db.add(
                Run(
                    id=run_id,
                    session_id="dialog",
                    status="completed",
                    created_at=BASE,
                    updated_at=BASE + timedelta(days=1),
                )
            )
            await db.commit()
        async with activity_client(activity_sessions) as api:
            before = await api.get("/api/v1/sessions")
            assert [row["session_id"] for row in before.json()["items"]] == [
                "other",
                "dialog",
                "oldest",
            ]
            assert all(row["last_message_at"] is None for row in before.json()["items"])
            messages = MessageDAO(activity_sessions)
            saved = await messages.create_message(
                session_id="dialog",
                run_id=run_id,
                role="assistant",
                content="Синтетический ответ",
                sequence=0,
            )
            message_time = BASE + timedelta(days=3)
            # Фиксируем время события явно, независимо от часов машины.
            async with activity_sessions() as db:
                await db.execute(
                    update(Message).where(Message.id == saved.id).values(created_at=message_time)
                )
                await db.commit()
            activity, item, snapshot = await read_activity(api, "dialog")
            assert activity == message_time
            assert timestamp(item["last_message_at"]) == message_time
            assert [message["content"] for message in snapshot["messages"]] == [
                "Синтетический ответ"
            ]
            listing = await api.get("/api/v1/sessions")
            assert [row["session_id"] for row in listing.json()["items"]] == [
                "dialog",
                "other",
                "oldest",
            ]
            await messages.create_message(
                session_id="dialog",
                run_id=run_id,
                role="assistant",
                content="Синтетический ответ",
                sequence=0,
            )
            assert (await read_activity(api, "dialog"))[0] == message_time

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "document_time", [BASE + timedelta(days=1), datetime(2100, 1, 1, tzinfo=UTC)]
)
def test_last_document_deletion_preserves_activity(activity_sessions, document_time) -> None:
    async def scenario() -> None:
        doc_id = uuid4()
        documents = DocumentDAO(activity_sessions)
        async with activity_sessions() as db:
            db.add(Session(id="documents", created_at=BASE, updated_at=BASE))
            await db.commit()
        await documents.create_document(
            session_id="documents",
            doc_id=doc_id,
            filename="synthetic.pdf",
            content_type="application/pdf",
            size_bytes=12,
            storage_key="synthetic/document.pdf",
        )
        async with activity_sessions() as db:
            await db.execute(
                update(Document).where(Document.id == doc_id).values(created_at=document_time)
            )
            await db.commit()
        async with activity_client(activity_sessions) as api:
            before, item, snapshot = await read_activity(api, "documents")
            assert before == document_time
            assert item["documents_count"] == 1
            assert [doc["id"] for doc in snapshot["documents"]] == [str(doc_id)]
            async with activity_sessions() as db:
                deletion_started = await db.scalar(select(func.clock_timestamp()))
            key = await documents.delete_document("documents", doc_id)
            async with activity_sessions() as db:
                deletion_finished = await db.scalar(select(func.clock_timestamp()))
            pending, item, snapshot = await read_activity(api, "documents")
            # Принятие удаления — новое событие; будущая дата не должна откатываться.
            assert max(before, deletion_started) <= pending <= max(before, deletion_finished)
            assert item["documents_count"] == 0
            assert snapshot["documents"] == []
            assert await documents.list_by_session("documents") == []
            assert await documents.get_document("documents", doc_id) is None
            assert await documents.get_document_for_cleanup("documents", doc_id) is not None
            assert await documents.delete_document("documents", doc_id) == key
            assert (await read_activity(api, "documents"))[0] == pending
            assert key is not None
            await documents.complete_document_deletion("documents", doc_id, storage_key=key)
            cleaned, item, snapshot = await read_activity(api, "documents")
            assert cleaned == pending
            assert item["documents_count"] == 0
            assert snapshot["documents"] == []
            assert await documents.get_document_for_cleanup("documents", doc_id) is None
            await documents.complete_document_deletion("documents", doc_id, storage_key=key)
            assert (await read_activity(api, "documents"))[0] == pending

    asyncio.run(scenario())
