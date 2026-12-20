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


def test_version_viewer(ui_api):
    from io import BytesIO

    from docx import Document
    from streamlit.testing.v1 import AppTest

    from edu_doc_agent.api import documents_router

    documents_router.get_settings().max_upload_file_bytes = 100_000
    api, state = ui_api
    sid = "synthetic-session"

    def upload(value, parent=None):
        file = BytesIO()
        doc = Document()
        doc.add_paragraph("<script>test</script>")
        doc.add_table(rows=1, cols=1).cell(0, 0).text = value
        for i in range(6):
            doc.add_paragraph(f"Контекст {i}")
        doc.save(file)
        item = api.upload(sid, "same.docx", file.getvalue(), "application/octet-stream", "rpd")
        record = next(d for d in state.rows.values() if str(d.id) == item.id)
        record.kind = "corrected_document" if parent else "input"
        record.derived_from = parent.id if parent else None
        record.registration_derived_from = record.derived_from
        return record

    first = upload("one")
    second = upload("two", first)
    last = upload("three", first)
    other = upload("four")
    ids = [str(d.id) for d in (first, second, last)]
    assert [d.id for d in api.versions(sid, ids[1])] == ids
    for a, b in [(0, 2), (2, 0), (1, 1)]:
        rows = api.diff(sid, ids[a], ids[b])
        values = ["one", "two", "three"]
        assert rows[2].left == f"| {values[a]} |"
        assert rows[2].right == f"| {values[b]} |"
    with pytest.raises(APIError, match="не найдены"):
        api.diff(sid, ids[0], str(other.id))
    with pytest.raises(APIError):
        api.versions("other", ids[0])

    viewer = AppTest.from_string(f"""
from ui.version_diff import show_versions
from ui.api_client import APIClient
show_versions(APIClient("http://testserver"), "{sid}", "{ids[1]}")
""").run()
    assert not viewer.exception
    dialog = viewer.get("dialog")[0].proto.dialog
    # Streamlit registers a dialog ID only when dismissal triggers a rerun.
    assert dialog.id and dialog.title == "Сравнение версий"
    assert [s.value for s in viewer.selectbox] == ids[1:]
    html = viewer.get("html")[0].proto.body
    assert "| two |" in html and "| three |" in html and "&lt;script&gt;" in html
    assert viewer.checkbox[0].value
    assert "Контекст 5" not in html and "…" in html
    viewer.checkbox[0].uncheck().run()
    assert "Контекст 5" in viewer.get("html")[0].proto.body
    viewer.selectbox[0].select(ids[0]).run()
    assert "| one |" in viewer.get("html")[0].proto.body
    viewer.selectbox[1].select(ids[0]).run()
    assert "нет изменений" in viewer.info[0].value
    del state.files[first.storage_key]
    viewer.run()
    assert "недоступен" in viewer.warning[0].value
    second.derived_from = last.derived_from = None
    second.registration_derived_from = None
    viewer.run()
    assert not viewer.exception and not viewer.selectbox and not viewer.checkbox
    dialog = viewer.get("dialog")[0].proto.dialog
    assert dialog.id and dialog.title == "same.docx"
    preview = viewer.get("html")[0].proto.body
    assert preview.count("| two |") == 1
    assert "&lt;script&gt;" in preview and "Контекст 5" in preview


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
