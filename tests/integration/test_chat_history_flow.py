"""Контракт клиента Streamlit, HTTP API и мигрированной PostgreSQL."""

import asyncio
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from edu_doc_agent.api.dependencies import (
    get_arq_pool,
    get_document_dao,
    get_file_storage,
    get_message_dao,
    get_session_run_dao,
)
from edu_doc_agent.dao import (
    Document,
    DocumentDAO,
    LocalFileStorage,
    MessageDAO,
    Session,
    SessionRunDAO,
)
from edu_doc_agent.main import app
from ui.api_client import APIClient, APIError
from ui.models import Project
from ui.workspace import apply_snapshot

pytestmark = pytest.mark.integration
PDF = "application/pdf"
CONTENT = b"synthetic attachment"


@pytest.fixture
def chat_backend(migrated_database, tmp_path, monkeypatch, redis_pool):
    engine = create_async_engine(migrated_database.url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = {
        get_arq_pool: redis_pool,
        get_document_dao: DocumentDAO(sessions),
        get_file_storage: LocalFileStorage(tmp_path / "storage"),
        get_message_dao: MessageDAO(sessions),
        get_session_run_dao: SessionRunDAO(sessions),
    }

    def provide(value):
        return lambda: value

    for key, value in dependencies.items():
        monkeypatch.setitem(app.dependency_overrides, key, provide(value))
    app.state.redis_pool = redis_pool
    with TestClient(app) as http:
        yield http, sessions
    asyncio.run(engine.dispose())


def bind_ui_client(http, monkeypatch):
    client = APIClient()
    lost_uploads = set()

    def request(method, path, expected=200, **kwargs):
        response = http.request(method, path, **kwargs)
        if response.status_code != expected:
            raise APIError(response.text, response.status_code)
        upload_id = kwargs.get("data", {}).get("upload_id")
        if upload_id in lost_uploads:
            lost_uploads.remove(upload_id)
            raise APIError("synthetic lost response after commit")
        return response

    monkeypatch.setattr(client, "_request", request)
    return client, lost_uploads


def attachment_item(filename, status="unknown", detail=None):
    return {
        "upload_id": str(uuid4()),
        "filename": filename,
        "status": status,
        "detail": detail,
    }


def attachment(filename, kind, *items):
    return {
        "attachment_id": str(uuid4()),
        "filename": filename,
        "kind": kind,
        "items": list(items),
    }


def test_zip_reopens_and_retries_by_stable_identity(
    chat_backend, redis_pool, monkeypatch, tmp_path
):
    http, _ = chat_backend
    client, lost_uploads = bind_ui_client(http, monkeypatch)
    session_id = client.create_session("Synthetic ZIP", "").session_id
    mid = str(uuid4())
    first = attachment_item("chapter/plan.pdf")
    skipped = attachment_item("README.txt", "skipped", "Формат не поддерживается")
    second = attachment_item("matrix.pdf")
    zip_files = attachment("package-original.zip", "zip", first, skipped, second)
    content = "  Проверь пакет\n"
    message = client.create_message(session_id, mid, content, [zip_files])
    assert message.run_id is None

    lost_uploads.add(first["upload_id"])
    with pytest.raises(APIError, match="synthetic lost response"):
        client.upload_message_document(
            session_id, mid, first["upload_id"], "plan.pdf", CONTENT, PDF
        )

    reopened, _ = bind_ui_client(http, monkeypatch)
    snapshot = reopened.snapshot(session_id)
    assert snapshot is not None
    project = Project.from_session(snapshot)
    apply_snapshot(project, snapshot)
    [message] = project.messages
    assert message.content == content
    assert message.run_id is None
    [saved_zip] = message.attachments
    assert saved_zip.filename == "package-original.zip"
    assert [item.filename for item in saved_zip.items] == [
        "chapter/plan.pdf",
        "README.txt",
        "matrix.pdf",
    ]
    assert [item.status for item in saved_zip.items] == ["uploaded", "skipped", "unknown"]
    original_id = saved_zip.items[0].document_id
    assert original_id
    redis_pool.enqueue_job.assert_not_awaited()

    with pytest.raises(APIError) as incomplete:
        reopened.process(session_id, message_id=mid)
    assert incomplete.value.status == 409
    redis_pool.enqueue_job.assert_not_awaited()

    replay = reopened.upload_message_document(
        session_id, mid, first["upload_id"], "plan.pdf", CONTENT, PDF
    )
    assert replay.id == original_id
    with pytest.raises(APIError) as conflict:
        reopened.upload_message_document(
            session_id, mid, first["upload_id"], "plan.pdf", b"changed bytes", PDF
        )
    assert conflict.value.status == 409
    assert len(reopened.documents(session_id)) == 1
    assert len([path for path in (tmp_path / "storage").rglob("*") if path.is_file()]) == 1

    rejected = {**second, "status": "rejected", "detail": "Файл пуст"}
    patch = {**zip_files, "items": [rejected]}
    message = reopened.update_message_attachments(session_id, mid, [patch])
    assert message.attachments[0].items[2].status == "rejected"
    reopened.upload_message_document(
        session_id, mid, second["upload_id"], "matrix.pdf", CONTENT, PDF
    )
    run = reopened.process(session_id, message_id=mid)
    assert reopened.process(session_id, message_id=mid).run_id == run.run_id
    redis_pool.enqueue_job.assert_awaited_once()
    snapshot = reopened.snapshot(session_id)
    assert snapshot is not None
    [message] = snapshot.messages
    assert message.run_id == run.run_id
    for transition in (reopened.archive_session, reopened.delete_session):
        with pytest.raises(APIError) as active_run:
            transition(session_id)
        assert active_run.value.status == 409

    reopened.cancel(session_id, run.run_id)
    reopened.update_pin(session_id, True)
    reopened.delete_session(session_id)
    with pytest.raises(APIError) as old_run_url:
        reopened.status(session_id, run.run_id)
    assert old_run_url.value.status == 404


def test_file_only_and_chat_visibility(chat_backend, redis_pool, monkeypatch, tmp_path):
    http, sessions = chat_backend
    client, _ = bind_ui_client(http, monkeypatch)
    session_id = client.create_session("Synthetic file only", "").session_id
    mid = str(uuid4())
    file = attachment_item("plan.pdf")
    client.create_message(session_id, mid, "", [attachment("plan.pdf", "file", file)])
    document = client.upload_message_document(
        session_id, mid, file["upload_id"], "plan.pdf", CONTENT, PDF
    )
    with pytest.raises(APIError) as file_only:
        client.process(session_id, message_id=mid)
    assert file_only.value.status in {409, 422}
    redis_pool.enqueue_job.assert_not_awaited()

    assert client.update_pin(session_id, True).pinned
    reopened, _ = bind_ui_client(http, monkeypatch)
    [listed] = reopened.sessions()
    assert listed.pinned
    snapshot = reopened.snapshot(session_id)
    assert snapshot is not None and snapshot.pinned and snapshot.last_run is None
    [message] = snapshot.messages
    assert message.content == "" and message.run_id is None
    assert message.attachments[0].items[0].document_id == document.id

    archived = reopened.archive_session(session_id)
    assert archived.status == "archived" and not archived.pinned
    assert reopened.download(session_id, document.id) == CONTENT
    with pytest.raises(APIError) as archived_pin:
        reopened.update_pin(session_id, True)
    assert archived_pin.value.status == 409
    [listed] = reopened.sessions("archived")
    assert not listed.pinned
    restored = reopened.restore_session(session_id)
    assert restored.status == "active" and not restored.pinned
    refreshed, _ = bind_ui_client(http, monkeypatch)
    assert refreshed.sessions("archived") == []
    [active] = refreshed.sessions("active")
    assert active.session_id == session_id and not active.pinned
    persisted = refreshed.snapshot(session_id)
    assert persisted is not None and persisted.status == "active"

    reopened.archive_session(session_id)
    reopened.delete_session(session_id)
    assert reopened.sessions() == []
    assert reopened.snapshot(session_id) is None
    for operation in [
        lambda: reopened.documents(session_id),
        lambda: reopened.download(session_id, document.id),
        lambda: reopened.delete(session_id, document.id),
        lambda: reopened.upload(session_id, "new.pdf", CONTENT, PDF),
        lambda: reopened.create_message(session_id, str(uuid4()), "Старая ссылка", []),
        lambda: reopened.process(session_id, "Старая ссылка"),
        lambda: reopened.update_pin(session_id, True),
    ]:
        with pytest.raises(APIError) as deleted:
            operation()
        assert deleted.value.status == 404
    redis_pool.enqueue_job.assert_not_awaited()

    async def assert_tombstone():
        async with sessions() as db:
            row = await db.scalar(select(Session).where(Session.id == session_id))
            assert row is not None and row.status == "deleted" and not row.pinned
            document_row = await db.scalar(
                select(Document).where(Document.session_id == session_id)
            )
            assert document_row is not None
            assert (
                await LocalFileStorage(tmp_path / "storage").read(document_row.storage_key)
                == CONTENT
            )

    asyncio.run(assert_tombstone())
