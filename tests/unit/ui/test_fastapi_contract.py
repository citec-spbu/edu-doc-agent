"""Exercise the UI client against actual FastAPI routes with existing DAO doubles."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from edu_doc_agent.api.dependencies import get_message_dao
from edu_doc_agent.main import app
from tests.unit.api.test_documents_contract import CONTENT
from ui.api_client import APIClient, APIError


@pytest.fixture
def ui_api(monkeypatch, client, documents_api):
    # documents_api после client: общий client подменяет DocumentDAO пустым двойником
    documents_api.dao.list_by_run.return_value = []
    original = httpx.Client

    class Transport(httpx.BaseTransport):
        def handle_request(self, request):
            request.read()
            response = documents_api.client.request(
                request.method, str(request.url), headers=request.headers, content=request.content
            )
            return httpx.Response(
                response.status_code, headers=response.headers, content=response.content
            )

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=Transport(), **kwargs))
    return APIClient("http://testserver"), documents_api


def test_real_routes_upload_list_download_delete_process_status(ui_api):
    api, state = ui_api
    session_id = "synthetic-session"
    document = api.upload(session_id, "синтетика.pdf", CONTENT, "application/pdf", "rpd")
    assert document.doc_type == "rpd"
    assert api.documents(session_id) == [document]
    assert api.download(session_id, document.id) == CONTENT
    assert api.documents("other") == []
    api.delete(session_id, document.id)
    assert api.documents(session_id) == []
    run = api.process(session_id, "сверь документы")
    status = api.status(session_id, run.run_id)
    assert status.status == "queued" and status.updated_at is not None
    with pytest.raises(APIError) as error:
        api.process(session_id, "сверь документы")
    assert error.value.status == 409
    with pytest.raises(APIError) as error:
        api.status("other", run.run_id)
    assert error.value.status == 404


def test_zip_member_uses_saved_message_and_upload_id_routes(ui_api, monkeypatch):
    api, state = ui_api
    session_id = "synthetic-zip-session"
    message_id = str(uuid4())
    upload_id = str(uuid4())
    attachment_id = str(uuid4())
    message_dao = AsyncMock()
    message_dao.create_submission.return_value = SimpleNamespace(
        id=message_id,
        session_id=session_id,
        run_id=None,
        role="user",
        content="",
        sequence=0,
        created_at=datetime.now(UTC),
        attachments=[
            {
                "attachment_id": attachment_id,
                "filename": "package.ZIP",
                "kind": "zip",
                "items": [
                    {"upload_id": upload_id, "filename": "folder/plan.PDF", "status": "unknown"}
                ],
            }
        ],
    )
    monkeypatch.setitem(app.dependency_overrides, get_message_dao, lambda: message_dao)
    api.create_message(
        session_id,
        message_id,
        "",
        [
            {
                "attachment_id": attachment_id,
                "filename": "package.ZIP",
                "kind": "zip",
                "items": [
                    {"upload_id": upload_id, "filename": "folder/plan.PDF", "status": "unknown"}
                ],
            }
        ],
    )
    document = api.upload_message_document(
        session_id, message_id, upload_id, "folder/plan.PDF", CONTENT, "application/pdf"
    )
    assert document.filename == "plan.PDF"
    assert document.content_type == "application/pdf"
    assert api.download(session_id, document.id) == CONTENT
    message_dao.create_submission.assert_awaited_once()
    assert message_dao.create_submission.await_args.kwargs["message_id"].hex == message_id.replace(
        "-", ""
    )
    assert state.dao.create_document.await_args.kwargs["upload_id"].hex == upload_id.replace(
        "-", ""
    )
    assert state.dao.create_document.await_count == 1


def test_ui_stream_consumer_reads_real_fastapi_sse_route(dao, monkeypatch):
    async def scenario():
        run = await dao.create_queued_run("synthetic-sse")
        await dao.claim_run_for_execution(run.id)
        await dao.mark_run_failed(run.id, error_message="Синтетическая ошибка")
        original = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: original(transport=httpx.ASGITransport(app=app), **kwargs),
        )
        api = APIClient("http://testserver")
        events = [event async for event in api.run_events("synthetic-sse", str(run.id))]
        with pytest.raises(APIError) as error:
            [event async for event in api.run_events("other", str(run.id))]
        return events, error.value

    events, error = asyncio.run(scenario())
    assert len(events) == 1 and events[0].type == "failed"
    assert events[0].error_message == "Синтетическая ошибка"
    assert error.status == 404
