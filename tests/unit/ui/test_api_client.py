import json
from unittest.mock import Mock

import httpx
import pytest

from ui.api_client import APIClient, APIError

DOC = {
    "id": "doc-1",
    "session_id": "session",
    "filename": "тест.pdf",
    "content_type": "application/pdf",
    "size_bytes": 4,
    "doc_type": None,
    "derived_from": None,
    "created_at": "2026-11-28T10:00:00Z",
}
RUN = {"run_id": "run-1", "session_id": "session", "status": "queued"}
MESSAGE = {
    "id": "m-1",
    "session_id": "session",
    "run_id": "run-1",
    "role": "user",
    "content": "сверь документы",
    "sequence": 0,
    "created_at": "2026-11-28T10:01:00Z",
}
QUESTION = {
    "question_id": "q-1",
    "type": "confirmation",
    "question": "Применить изменение?",
    "options": ["Применить", "Отклонить"],
    "change_id": "c-1",
}
SNAPSHOT = {
    "session_id": "session",
    "status": "active",
    "created_at": "2026-11-28T10:00:00Z",
    "updated_at": "2026-11-28T10:02:00Z",
    "active_run": {**RUN, "status": "waiting_for_input", "question": QUESTION},
    "messages": [
        MESSAGE,
        {**MESSAGE, "id": "m-2", "role": "assistant", "content": "Найдено 2 нарушения."},
    ],
    "documents": [DOC],
}


@pytest.fixture
def http(monkeypatch):
    """Use actual httpx encoding, response parsing and client lifecycle."""
    requests = []
    handler = Mock(return_value=httpx.Response(200, json={"items": []}))
    original = httpx.Client
    clients = []

    def dispatch(request):
        requests.append(request)
        return handler(request)

    def factory(**kwargs):
        client = original(transport=httpx.MockTransport(dispatch), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "Client", factory)
    yield handler, requests
    assert all(client.is_closed for client in clients)
    assert all(request.extensions["timeout"]["connect"] == 3.0 for request in requests)


def test_wire_contracts(http):
    handler, requests = http
    api = APIClient("http://api:8000/")
    handler.return_value = httpx.Response(201, json=DOC)
    assert api.upload("s ?#%", "тест.pdf", b"%PDF", "application/pdf", "rpd").id == "doc-1"
    request = requests[-1]
    assert request.method == "POST"
    assert request.url.raw_path == b"/api/v1/sessions/s%20%3F%23%25/documents"
    assert b'name="file"' in request.content
    assert b'name="doc_type"' in request.content and b"rpd" in request.content
    assert b"%PDF" in request.content
    assert "multipart/form-data; boundary=" in request.headers["content-type"]
    handler.return_value = httpx.Response(200, json={"items": [DOC]})
    assert api.documents("session")[0].filename == "тест.pdf"
    handler.return_value = httpx.Response(200, content=b"\x00%PDF\xff")
    assert api.download("session", "doc ?") == b"\x00%PDF\xff"
    assert requests[-1].url.raw_path.endswith(b"/documents/doc%20%3F")
    handler.return_value = httpx.Response(204)
    api.delete("session", "doc-1")
    assert requests[-1].method == "DELETE"
    assert requests[-1].url.path == "/api/v1/sessions/session/documents/doc-1"
    handler.return_value = httpx.Response(202, json=RUN)
    assert api.process("session", "сверь документы").run_id == "run-1"
    assert json.loads(requests[-1].content) == {"message": "сверь документы"}
    assert api.process("session", "что в РПД?", "qa").run_id == "run-1"
    assert json.loads(requests[-1].content) == {"message": "что в РПД?", "action": "qa"}
    handler.return_value = httpx.Response(202, json={**RUN, "status": "queued"})
    api.reply("session", "run-1", "q-1", "Применить")
    assert requests[-1].url.path == "/api/v1/sessions/session/runs/run-1/reply"
    assert json.loads(requests[-1].content) == {"question_id": "q-1", "answer": "Применить"}
    handler.return_value = httpx.Response(
        200,
        json={**RUN, "status": "running", "cancel_requested_at": "2026-12-12T10:00:00Z"},
    )
    cancelled = api.cancel("session", "run-1")
    assert cancelled.status == "running"
    assert cancelled.cancel_requested_at is not None
    assert requests[-1].url.path == "/api/v1/sessions/session/runs/run-1/cancel"
    handler.return_value = httpx.Response(200, json=SNAPSHOT)
    snapshot = api.snapshot("session")
    assert [m.role for m in snapshot.messages] == ["user", "assistant"]
    assert snapshot.active_run.question.options == ["Применить", "Отклонить"]
    assert requests[-1].url.path == "/api/v1/sessions/session"
    handler.return_value = httpx.Response(404)
    assert api.snapshot("new-session") is None
    handler.return_value = httpx.Response(200, json={**RUN, "status": "running"})
    assert api.status("session", "run-1").status == "running"
    assert requests[-1].url.path == "/api/v1/sessions/session/runs/run-1"
    handler.return_value = httpx.Response(200)
    api.health()
    assert requests[-1].url.path == "/health"


def test_session_metadata_requests_and_list_pagination(http):
    handler, requests = http
    api = APIClient("http://api:8000")
    page = [{"session_id": f"session-{i}"} for i in range(200)]
    metadata = {"session_id": "older", "title": "Программа", "description": "Описание"}
    handler.side_effect = [
        httpx.Response(200, json={"items": page}),
        httpx.Response(200, json={"items": [page[-1], metadata]}),
        httpx.Response(201, json=metadata),
        httpx.Response(200, json={**metadata, "description": None}),
    ]
    sessions = api.sessions()
    assert len(sessions) == 201 and sessions[-1].session_id == "older"
    assert all(request.url.path == "/api/v1/sessions" for request in requests)
    assert [dict(request.url.params) for request in requests] == [
        {"status": "all", "limit": "200", "offset": "0"},
        {"status": "all", "limit": "200", "offset": "200"},
    ]
    assert api.create_session("Программа", "Описание") == sessions[-1]
    assert requests[-1].method == "POST"
    assert json.loads(requests[-1].content) == {"title": "Программа", "description": "Описание"}
    assert api.update_session("older", "Программа", "").description is None
    assert requests[-1].method == "PATCH" and requests[-1].url.path == "/api/v1/sessions/older"
    assert json.loads(requests[-1].content) == {"title": "Программа", "description": None}


def test_session_list_confirms_known_id_omitted_by_pagination_race(http):
    handler, requests = http
    api = APIClient("http://api:8000")
    first_page = [{"session_id": f"session-{index}"} for index in range(200)]
    recovered = {"session_id": "session-200", "title": "Still exists"}

    def respond(request):
        if request.url.path == "/api/v1/sessions":
            if request.url.params["offset"] == "0":
                return httpx.Response(200, json={"items": first_page})
            # Rows shifted between requests, so session-200 fell beyond this page.
            return httpx.Response(200, json={"items": [first_page[-1], {"session_id": "new"}]})
        if request.url.path == "/api/v1/sessions/session-200":
            return httpx.Response(200, json=recovered)
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    handler.side_effect = respond
    sessions = api.sessions(known_ids={"session-200"})

    confirmed = next(item for item in sessions if item.session_id == "session-200")
    assert confirmed.title == "Still exists"
    assert [request.url.params.get("offset") for request in requests[:2]] == ["0", "200"]
    assert requests[-1].url.path == "/api/v1/sessions/session-200"


def test_session_list_distinguishes_confirmed_missing_from_failed_confirmation(http):
    handler, _ = http
    api = APIClient("http://api:8000")
    first_page = [{"session_id": f"session-{index}"} for index in range(200)]
    shifted_page = {"items": [{"session_id": "new"}]}

    def respond(status):
        def route(request):
            if request.url.path == "/api/v1/sessions":
                return httpx.Response(
                    200,
                    json={"items": first_page}
                    if request.url.params["offset"] == "0"
                    else shifted_page,
                )
            return httpx.Response(status)

        return route

    handler.side_effect = respond(404)
    sessions = api.sessions(known_ids={"gone"})
    assert "gone" not in {item.session_id for item in sessions}

    handler.side_effect = respond(503)
    with pytest.raises(APIError):
        api.sessions(known_ids={"temporarily-unavailable"})


def test_message_upload_archive_pin_and_lifecycle_wire_contracts(http):
    handler, requests = http
    api = APIClient("http://api:8000")
    message = {
        "id": "00000000-0000-0000-0000-000000000001",
        "session_id": "session",
        "run_id": None,
        "role": "user",
        "content": "",
        "sequence": 0,
        "created_at": "2026-12-11T10:00:00Z",
        "attachments": [],
    }
    handler.return_value = httpx.Response(201, json=message)
    api.create_message("session", message["id"], "", [])
    assert requests[-1].url.path.endswith("/messages")
    assert json.loads(requests[-1].content) == {
        "message_id": message["id"],
        "content": "",
        "attachments": [],
    }
    handler.return_value = httpx.Response(200, json=message)
    api.update_message_attachments("session", message["id"], [])
    assert requests[-1].url.path.endswith(f"/messages/{message['id']}/attachments")
    assert json.loads(requests[-1].content) == {"attachments": []}
    handler.return_value = httpx.Response(201, json=DOC)
    api.upload_message_document(
        "session", message["id"], "upload-id", "folder/план.pdf", b"pdf", "application/pdf"
    )
    assert b'name="message_id"' in requests[-1].content
    assert b'name="upload_id"' in requests[-1].content
    assert b'filename="\xd0\xbf\xd0\xbb\xd0\xb0\xd0\xbd.pdf"' in requests[-1].content
    handler.return_value = httpx.Response(200, json={"session_id": "session", "pinned": True})
    api.update_pin("session", True)
    assert json.loads(requests[-1].content) == {"pinned": True}
    handler.return_value = httpx.Response(200, json={"session_id": "session", "status": "archived"})
    api.archive_session("session")
    assert requests[-1].url.path.endswith("/archive")
    handler.return_value = httpx.Response(200, json={"session_id": "session", "status": "active"})
    assert api.restore_session("session").status == "active"
    assert requests[-1].method == "POST" and requests[-1].url.path.endswith("/restore")
    handler.return_value = httpx.Response(204)
    api.delete_session("session")
    assert requests[-1].method == "DELETE"


@pytest.mark.parametrize("status", [400, 404, 409, 413, 415, 422, 500, 503])
@pytest.mark.parametrize("operation", ["upload", "delete", "process"])
def test_mutations_are_never_retried_and_errors_are_safe(http, status, operation):
    handler, requests = http
    handler.return_value = httpx.Response(status, text="secret internal traceback")
    api = APIClient()
    with pytest.raises(APIError) as error:
        if operation == "upload":
            api.upload("s", "a.pdf", b"pdf", "application/pdf")
        elif operation == "delete":
            api.delete("s", "d")
        else:
            api.process("s", "сверь")
    assert error.value.status == status
    assert "secret" not in str(error.value)
    assert len(requests) == 1


@pytest.mark.parametrize("operation", ["upload", "delete", "process", "documents", "status"])
def test_network_failure_is_safe_and_single_attempt(http, operation):
    handler, requests = http
    handler.side_effect = httpx.ReadTimeout("secret URL")
    args = {
        "upload": ("s", "a.pdf", b"pdf", "application/pdf"),
        "delete": ("s", "d"),
        "process": ("s", "сверь"),
        "documents": ("s",),
        "status": ("s", "r"),
    }
    with pytest.raises(APIError, match="Не удалось"):
        getattr(APIClient(), operation)(*args[operation])
    assert len(requests) == 1


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"items": [123]}'])
def test_invalid_list_response(http, body):
    handler, _ = http
    handler.return_value = httpx.Response(200, content=body)
    with pytest.raises(APIError, match="формата"):
        APIClient().documents("s")


@pytest.mark.parametrize("session_id,encoded", [("..", "%2E%2E"), ("s/a", "s%2Fa")])
def test_identifiers_stay_in_their_segment(http, session_id, encoded):
    _, requests = http
    APIClient().documents(session_id)
    assert requests[-1].url.raw_path == f"/api/v1/sessions/{encoded}/documents".encode()


def test_invalid_api_url_is_safe():
    with pytest.raises(APIError, match="Не удалось"):
        APIClient("http://api:invalid-port").health()
