"""Регрессии истории отправок и видимости чатов на мигрированной PostgreSQL."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from edu_doc_agent.dao import ActiveRunConflictError, DocumentDAO, MessageDAO, SessionRunDAO
from edu_doc_agent.dao.chat_state import (
    SessionReadOnlyError,
    SessionUnavailableError,
    SubmissionConflictError,
    SubmissionNotFoundError,
)
from edu_doc_agent.dao.models import Document, Message, Session
from tests.integration.dao.support import Database, assert_pg_error

pytestmark = pytest.mark.integration


def test_zip_with_only_skipped_files_waits_for_document(migrated_database: Database) -> None:
    async def scenario() -> None:
        engine = create_async_engine(migrated_database.url, poolclass=NullPool)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            chats = SessionRunDAO(sessions)
            messages = MessageDAO(sessions)
            session_id = "course-archive-files"
            message_id, upload_id, doc_id = uuid4(), uuid4(), uuid4()
            await chats.create_session(session_id)
            await messages.create_submission(
                session_id=session_id,
                message_id=message_id,
                content="Проверить пакет документов",
                attachments=[
                    {
                        "attachment_id": uuid4(),
                        "filename": "package.zip",
                        "kind": "zip",
                        "items": [
                            {"upload_id": uuid4(), "filename": "readme.txt", "status": "skipped"}
                        ],
                    }
                ],
            )
            with pytest.raises(SubmissionConflictError, match="No document has been uploaded"):
                await chats.create_queued_run_for_message(session_id, message_id)

            await messages.add_attachments(
                session_id=session_id,
                message_id=message_id,
                attachments=[
                    {
                        "attachment_id": uuid4(),
                        "filename": "plan.pdf",
                        "kind": "file",
                        "items": [
                            {"upload_id": upload_id, "filename": "plan.pdf", "status": "unknown"}
                        ],
                    }
                ],
            )
            await DocumentDAO(sessions).create_document(
                session_id=session_id,
                doc_id=doc_id,
                filename="plan.pdf",
                content_type="application/pdf",
                size_bytes=10,
                storage_key="synthetic/plan.pdf",
                message_id=message_id,
                upload_id=upload_id,
                content_digest="a" * 64,
            )
            run, created = await chats.create_queued_run_for_message(session_id, message_id)
            assert created and run.input_message == "Проверить пакет документов"
            snapshot = await chats.get_session_snapshot(session_id)
            assert snapshot is not None
            [message] = snapshot.messages
            assert message.run_id == run.id
            assert [item["filename"] for item in message.attachments] == ["package.zip", "plan.pdf"]
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_concurrent_upload_replay_and_document_removal(migrated_database: Database) -> None:
    async def scenario() -> None:
        engine = create_async_engine(migrated_database.url, poolclass=NullPool)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            chats, messages, documents = (
                SessionRunDAO(sessions),
                MessageDAO(sessions),
                DocumentDAO(sessions),
            )
            await chats.create_session("course-a")
            await chats.create_session("course-b")
            message_id, attachment_id, upload_id = uuid4(), uuid4(), uuid4()
            attachment = {
                "attachment_id": attachment_id,
                "filename": "package.zip",
                "kind": "zip",
                "items": [
                    {"upload_id": upload_id, "filename": "dir/plan.pdf", "status": "unknown"}
                ],
            }
            draft = {"message_id": message_id, "content": "", "attachments": [attachment]}
            await messages.create_submission(session_id="course-a", **draft)
            with pytest.raises(SubmissionNotFoundError):
                await messages.create_submission(session_id="course-b", **draft)

            async def upload(digest: str = "a" * 64):
                doc_id = uuid4()
                return await documents.create_document(
                    session_id="course-a",
                    doc_id=doc_id,
                    filename="plan.pdf",
                    content_type="application/pdf",
                    size_bytes=10,
                    storage_key=f"synthetic/{doc_id}",
                    message_id=message_id,
                    upload_id=upload_id,
                    content_digest=digest,
                )

            first, second = await asyncio.gather(upload(), upload())
            assert second.id == first.id
            assert [doc.id for doc in await documents.list_by_session("course-a")] == [first.id]
            with pytest.raises(SubmissionConflictError):
                await upload("b" * 64)

            key = await documents.delete_document("course-a", first.id)
            assert key == first.storage_key
            await documents.complete_document_deletion("course-a", first.id, storage_key=key)
            assert (await upload()).id == first.id
            assert await documents.list_by_session("course-a") == []

            replay = await messages.create_submission(session_id="course-a", **draft)
            updated = await messages.add_attachments(
                session_id="course-a", message_id=message_id, attachments=[attachment]
            )
            [item] = replay.attachments[0]["items"]
            assert item["status"] == "uploaded" and item["document_id"] == str(first.id)
            assert updated.attachments == replay.attachments
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_deleted_chat_retains_history_and_pin_constraint(migrated_database: Database) -> None:
    async def scenario() -> None:
        engine = create_async_engine(migrated_database.url, poolclass=NullPool)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            chats, messages, documents = (
                SessionRunDAO(sessions),
                MessageDAO(sessions),
                DocumentDAO(sessions),
            )
            session_id = "course-chat"
            await chats.create_session(session_id)
            await chats.update_session(session_id, pinned=True)
            message_id = uuid4()
            await messages.create_submission(
                session_id=session_id, message_id=message_id, content=" Text  ", attachments=[]
            )
            doc_id = uuid4()
            upload = {
                "session_id": session_id,
                "doc_id": doc_id,
                "filename": "plan.pdf",
                "content_type": "application/pdf",
                "size_bytes": 10,
                "storage_key": "synthetic/plan.pdf",
            }
            await documents.create_document(**upload)
            assert not (await chats.archive_session(session_id)).pinned
            with pytest.raises(SessionReadOnlyError):
                await chats.create_queued_run(session_id)
            assert not (await chats.restore_session(session_id)).pinned
            await chats.update_session(session_id, pinned=True)

            await chats.delete_session(session_id)
            assert await chats.get_session_snapshot(session_id) is None
            with pytest.raises(SessionUnavailableError):
                await chats.restore_session(session_id)
            with pytest.raises(SessionUnavailableError):
                await documents.create_document(**upload)
            with pytest.raises(SessionUnavailableError):
                await chats.create_queued_run(session_id)
            assert await chats.list_sessions(status=None) == []
            assert await documents.get_document(session_id, doc_id) is None

            async with sessions() as db:
                stored = await db.scalar(select(Session).where(Session.id == session_id))
                assert stored is not None and stored.status == "deleted" and not stored.pinned
                assert await db.get(Message, message_id) is not None
                assert await db.get(Document, doc_id) is not None
                stored.pinned = True
                with pytest.raises(IntegrityError) as raised:
                    await db.flush()
                assert_pg_error(raised.value, "23514", "ck_sessions_pinned_active")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_visibility_transitions_serialize_with_writers(migrated_database: Database) -> None:
    async def scenario() -> None:
        engine = create_async_engine(migrated_database.url, poolclass=NullPool)
        commit_entered = asyncio.Event()
        finish_commit = asyncio.Event()
        competing_read = asyncio.Event()

        class PauseAtCommit(AsyncSession):
            async def commit(self) -> None:
                commit_entered.set()
                await asyncio.wait_for(finish_commit.wait(), 5)
                await super().commit()

        class ObserveSessionRead(AsyncSession):
            async def scalar(self, *args, **kwargs):
                competing_read.set()
                return await super().scalar(*args, **kwargs)

        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            blocking_sessions = async_sessionmaker(
                engine, class_=PauseAtCommit, expire_on_commit=False
            )
            competing_sessions = async_sessionmaker(
                engine, class_=ObserveSessionRead, expire_on_commit=False
            )
            chats = SessionRunDAO(sessions)
            paused_chats = SessionRunDAO(blocking_sessions)
            competing_chats = SessionRunDAO(competing_sessions)
            session_id = "course-race"
            await chats.create_session(session_id)

            async with asyncio.TaskGroup() as group:
                creation = group.create_task(paused_chats.create_queued_run(session_id))
                await asyncio.wait_for(commit_entered.wait(), 5)

                async def try_archive() -> None:
                    with pytest.raises(ActiveRunConflictError):
                        await competing_chats.archive_session(session_id)

                group.create_task(try_archive())
                await asyncio.wait_for(competing_read.wait(), 5)
                finish_commit.set()
            await chats.cancel_run(session_id, creation.result().id)
            snapshot = await chats.get_session_snapshot(session_id)
            assert snapshot is not None and snapshot.session.status == "active"

            commit_entered.clear()
            finish_commit.clear()
            competing_read.clear()
            doc_id, message_id, upload_id = uuid4(), uuid4(), uuid4()
            await MessageDAO(sessions).create_submission(
                session_id=session_id,
                message_id=message_id,
                content="",
                attachments=[
                    {
                        "attachment_id": uuid4(),
                        "filename": "plan.pdf",
                        "kind": "file",
                        "items": [
                            {"upload_id": upload_id, "filename": "plan.pdf", "status": "unknown"}
                        ],
                    }
                ],
            )

            async def try_upload() -> None:
                with pytest.raises(SessionUnavailableError):
                    await DocumentDAO(competing_sessions).create_document(
                        session_id=session_id,
                        doc_id=doc_id,
                        filename="plan.pdf",
                        content_type="application/pdf",
                        size_bytes=10,
                        storage_key="synthetic/plan.pdf",
                        message_id=message_id,
                        upload_id=upload_id,
                        content_digest="a" * 64,
                    )

            async with asyncio.TaskGroup() as group:
                group.create_task(paused_chats.delete_session(session_id))
                await asyncio.wait_for(commit_entered.wait(), 5)
                group.create_task(try_upload())
                await asyncio.wait_for(competing_read.wait(), 5)
                finish_commit.set()
            async with sessions() as db:
                assert await db.get(Document, doc_id) is None
                message = await db.get(Message, message_id)
                assert (
                    message is not None
                    and message.attachments[0]["items"][0]["status"] == "unknown"
                )
        finally:
            await engine.dispose()

    asyncio.run(scenario())
