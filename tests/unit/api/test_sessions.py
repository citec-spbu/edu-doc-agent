"""Контракт HTTP → очередь, включая регрессии из PR #29."""

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError, ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from edu_doc_agent.api import router as api_router
from edu_doc_agent.api.schemas import ProcessRequest
from edu_doc_agent.dao import Document, LocalFileStorage
from edu_doc_agent.main import app
from tests.fakes import InMemorySessionRunDAO

_PROCESS_PAYLOAD = {"message": "Проверь документы"}


@pytest.mark.parametrize("question_fields", [{}, {"question_id": "invalid"}])
def test_reply_requires_question_id(client, redis_pool, question_fields) -> None:
    response = client.post(
        f"/api/v1/sessions/unit-reply/runs/{uuid4()}/reply",
        json={"answer": "2026", **question_fields},
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "question_id"]
    redis_pool.enqueue_job.assert_not_awaited()


@pytest.mark.parametrize("selection", [{}, {"edits": ["Правка 1", "Правка 2"]}])
def test_get_run_preserves_optional_edit_groups(client, dao, selection) -> None:
    run = asyncio.run(dao.create_queued_run("unit-edit-groups"))
    run.status = "waiting_for_input"
    run.pending_question = {
        "question_id": str(uuid4()),
        "type": "confirmation",
        "question": "Применить изменение?",
        "options": ["Применить", "Отклонить"],
        "change_id": "change",
        **selection,
    }

    response = client.get(f"/api/v1/sessions/{run.session_id}/runs/{run.id}")

    assert response.status_code == 200
    assert response.json()["question"] == run.pending_question


@pytest.mark.parametrize("status", ["queued", "failed", "cancelled"])
def test_get_reads_run_documents_without_redis(
    client, dao, run_document_dao, redis_pool, status
) -> None:
    run = asyncio.run(dao.create_queued_run("unit-results"))
    run.status = status
    output_id = uuid4()
    run_document_dao.list_by_run.return_value = [
        Document(
            id=output_id,
            session_id="unit-results",
            run_id=run.id,
            kind="check_protocol",
            filename="protocol.md",
            content_type="text/markdown",
            size_bytes=12,
            created_at=datetime(2026, 11, 29, tzinfo=UTC),
        )
    ]
    # GET не должен даже зависеть от наличия пула Redis в приложении.
    del app.state.redis_pool
    response = client.get(f"/api/v1/sessions/unit-results/runs/{run.id}")
    assert response.status_code == 200
    assert response.json()["files"] == [
        {
            "id": str(output_id),
            "session_id": "unit-results",
            "run_id": str(run.id),
            "kind": "check_protocol",
            "filename": "protocol.md",
            "content_type": "text/markdown",
            "size_bytes": 12,
            "doc_type": None,
            "derived_from": None,
            "created_at": "2026-11-29T00:00:00Z",
        }
    ]
    run_document_dao.list_by_run.assert_awaited_once_with(session_id="unit-results", run_id=run.id)
    assert not redis_pool.mock_calls


@pytest.mark.parametrize("status", ["queued", "failed", "cancelled"])
def test_get_does_not_mask_document_dao_errors(dao, run_document_dao, redis_pool, status) -> None:
    run = asyncio.run(dao.create_queued_run("unavailable-documents"))
    run.status = status
    run_document_dao.list_by_run.side_effect = RuntimeError("synthetic document lookup failure")
    app.state.redis_pool = redis_pool
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(f"/api/v1/sessions/unavailable-documents/runs/{run.id}")
    assert response.status_code == 500
    run_document_dao.list_by_run.assert_awaited_once_with(
        session_id="unavailable-documents", run_id=run.id
    )
    assert not redis_pool.mock_calls


@pytest.fixture
def fast_enqueue_timeout(monkeypatch: pytest.MonkeyPatch) -> float:
    """Ускоряем продуктовый deadline постановки в очередь: 0.05 с вместо 2.0 с."""
    deadline = 0.05
    # Меняется только число в роуте; таймеры HTTP-клиента и самого теста не затронуты.
    monkeypatch.setattr(api_router, "ENQUEUE_DEADLINE_SECONDS", deadline)
    return deadline


@pytest.mark.parametrize("session_id", ["test-123", "сессия-ОП", "arbitrary.string"])
def test_process_enqueues_job_with_response_identifiers(
    client: TestClient, redis_pool: AsyncMock, session_id: str
) -> None:
    response = client.post(f"/api/v1/sessions/{session_id}/process", json=_PROCESS_PAYLOAD)

    assert response.status_code == 202
    body = response.json()
    assert set(body) == {"run_id", "session_id", "status"}
    UUID(body["run_id"])  # Контракт требует корректный UUID без ограничения версии.
    assert body["session_id"] == session_id
    assert body["status"] == "queued"
    redis_pool.enqueue_job.assert_awaited_once_with(
        "process_session_task",
        session_id=session_id,
        run_id=body["run_id"],
        _job_id=body["run_id"],
    )


def test_session_id_with_backslash_is_preserved_by_api_and_storage(
    client: TestClient, dao: InMemorySessionRunDAO, tmp_path: Path
) -> None:
    session_id = r"faculty\group"
    encoded_id = quote(session_id, safe="")
    response = client.post(f"/api/v1/sessions/{encoded_id}/process", json=_PROCESS_PAYLOAD)

    assert response.status_code == 202
    assert response.json()["session_id"] == session_id
    assert dao.sessions[session_id].id == session_id

    async def scenario() -> None:
        storage = LocalFileStorage(tmp_path / "storage")
        key = await storage.save(
            session_id=dao.sessions[session_id].id,
            doc_id="report",
            filename="report.docx",
            content=b"report",
        )
        assert len(Path(key).parts) == 3
        assert session_id not in key
        assert await storage.read(key) == b"report"

    asyncio.run(scenario())


def test_different_sessions_create_distinct_runs(client: TestClient, redis_pool: AsyncMock) -> None:
    responses = [
        client.post(f"/api/v1/sessions/{session_id}/process", json=_PROCESS_PAYLOAD)
        for session_id in ("first-session", "second-session")
    ]

    assert [response.status_code for response in responses] == [202, 202]
    ids = [response.json()["run_id"] for response in responses]
    assert ids[0] != ids[1]
    assert redis_pool.enqueue_job.await_count == 2
    assert [call.kwargs["_job_id"] for call in redis_pool.enqueue_job.await_args_list] == ids


def test_response_does_not_wait_for_worker(client: TestClient, redis_pool: AsyncMock) -> None:
    # Объект задания не обязан предоставлять результат во время HTTP-запроса.
    job = redis_pool.enqueue_job.return_value
    job.result = AsyncMock(side_effect=AssertionError("API must not wait for the worker"))

    assert client.post("/api/v1/sessions/pending/process", json=_PROCESS_PAYLOAD).status_code == 202
    job.result.assert_not_awaited()


# PR #29 P3: https://github.com/citec-spbu/edu-doc-agent/pull/29#discussion_r4478047239
@pytest.mark.pr_review
def test_unconfirmed_enqueue_does_not_claim_a_new_job(
    client: TestClient, redis_pool: AsyncMock
) -> None:
    redis_pool.enqueue_job.return_value = None

    response = client.post("/api/v1/sessions/unconfirmed/process", json=_PROCESS_PAYLOAD)

    assert response.status_code == 503
    assert set(response.json()) == {"detail"}
    assert isinstance(response.json()["detail"], str)
    redis_pool.enqueue_job.assert_awaited_once()


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        pytest.param(TimeoutError("synthetic-private-details"), 503, id="python-timeout"),
        pytest.param(RedisConnectionError("synthetic-private-details"), 503, id="redis-connection"),
        pytest.param(RedisTimeoutError("synthetic-private-details"), 503, id="redis-timeout"),
        pytest.param(RedisError("synthetic-private-details"), 503, id="redis-base-error"),
        pytest.param(ResponseError("synthetic-private-details"), 503, id="redis-response-error"),
        pytest.param(RuntimeError("synthetic-private-details"), 500, id="internal-error"),
    ],
)
# PR #29 P2: https://github.com/citec-spbu/edu-doc-agent/pull/29#discussion_r4478029967
@pytest.mark.pr_review
def test_queue_errors_have_a_service_error_response(
    redis_pool: AsyncMock,
    dao: InMemorySessionRunDAO,
    error: Exception,
    expected_status: int,
) -> None:
    app.state.redis_pool = redis_pool
    redis_pool.enqueue_job.side_effect = error
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/api/v1/sessions/unavailable/process", json=_PROCESS_PAYLOAD)

    assert response.status_code == expected_status
    body = response.json()
    assert set(body) == {"detail"}
    assert isinstance(body["detail"], str) and body["detail"]
    assert str(error) not in response.text
    redis_pool.enqueue_job.assert_awaited_once()
    assert [run.status for run in dao.runs.values()] == ["failed"]


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        pytest.param(RedisError("synthetic redis failure"), 503, id="redis"),
        pytest.param(RuntimeError("synthetic internal failure"), 500, id="internal"),
    ],
)
def test_queue_error_logs_include_session_and_cause(
    client: TestClient,
    redis_pool: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    expected_status: int,
) -> None:
    redis_pool.enqueue_job.side_effect = error

    with caplog.at_level(logging.ERROR, logger=api_router.__name__):
        response = client.post("/api/v1/sessions/logged-session/process", json=_PROCESS_PAYLOAD)

    assert response.status_code == expected_status
    records = [record for record in caplog.records if record.name == api_router.__name__]
    assert any(
        record.levelno == logging.ERROR
        and "logged-session" in record.getMessage()
        and str(error) in record.getMessage()
        for record in records
    )
    assert str(error) not in response.text


# PR #29 P2: https://github.com/citec-spbu/edu-doc-agent/pull/29#discussion_r4478029967
@pytest.mark.pr_review
def test_silent_redis_has_a_deadline_without_blind_retry(
    redis_pool: AsyncMock, dao: InMemorySessionRunDAO, fast_enqueue_timeout: float
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        cancelled = asyncio.Event()
        recorded_jobs = []

        async def written_but_no_reply(*args, **kwargs):
            recorded_jobs.append(kwargs["_job_id"])
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        redis_pool.enqueue_job.side_effect = written_but_no_reply
        app.state.redis_pool = redis_pool
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            request = asyncio.create_task(
                client.post("/api/v1/sessions/silent/process", json=_PROCESS_PAYLOAD)
            )
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                health = await client.get("/health")
                assert health.status_code == 200
                # Watchdog с запасом относительно короткого тестового таймера.
                done, _ = await asyncio.wait({request}, timeout=2)
                assert done, "enqueue_job did not stop after its deadline"
                response = request.result()
                assert response.status_code == 503
                assert set(response.json()) == {"detail"}
                assert isinstance(response.json()["detail"], str) and response.json()["detail"]
                await asyncio.wait_for(cancelled.wait(), timeout=1)
                assert len(recorded_jobs) == 1
                redis_pool.enqueue_job.assert_awaited_once()
            finally:
                request.cancel()
                with suppress(asyncio.CancelledError):
                    await request

    asyncio.run(scenario())
    assert [run.status for run in dao.runs.values()] == ["failed"]


def test_enqueue_deadline_default() -> None:
    assert api_router.ENQUEUE_DEADLINE_SECONDS == 2.0


def test_failed_compensation_is_logged_without_hiding_enqueue_error(
    client: TestClient,
    redis_pool: AsyncMock,
    dao: InMemorySessionRunDAO,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    redis_pool.enqueue_job.side_effect = RedisConnectionError("synthetic enqueue failure")
    write_error = RuntimeError("synthetic compensation write failure")
    monkeypatch.setattr(dao, "mark_failed_if_queued", AsyncMock(side_effect=write_error))
    with caplog.at_level(logging.ERROR, logger=api_router.__name__):
        response = client.post(
            "/api/v1/sessions/compensation-failure/process", json=_PROCESS_PAYLOAD
        )
    assert response.status_code == 503
    run = next(iter(dao.runs.values()))
    assert run.status == "queued"
    assert any(
        record.exc_info is not None
        and record.exc_info[1] is write_error
        and run.session_id in record.getMessage()
        and str(run.id) in record.getMessage()
        for record in caplog.records
    )
    assert str(write_error) not in response.text
    redis_pool.enqueue_job.assert_awaited_once()


def test_external_cancellation_reaches_enqueue_without_error_response_or_retry(
    redis_pool: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    dao = InMemorySessionRunDAO()

    async def scenario() -> None:
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def pending_enqueue(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        redis_pool.enqueue_job.side_effect = pending_enqueue
        request = asyncio.create_task(
            api_router.process_session(
                "cancelled-session",
                ProcessRequest(message="Проверь документы"),
                redis_pool,
                dao,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            assert request.cancelled()
            assert cancelled.is_set()
            redis_pool.enqueue_job.assert_awaited_once()
            # run не должен остаться висеть активным
            assert [r.status for r in dao.runs.values()] == ["failed"]
        finally:
            request.cancel()
            with suppress(asyncio.CancelledError):
                await request

    with caplog.at_level(logging.ERROR, logger=api_router.__name__):
        asyncio.run(scenario())
    assert not [r for r in caplog.records if r.name == api_router.__name__]


def test_openapi_exposes_process_contract(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"]["/api/v1/sessions/{session_id}/process"]["post"]

    assert operation["responses"]["202"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ProcessResponse"
    }
    response_schema = schema["components"]["schemas"]["ProcessResponse"]
    assert response_schema["properties"]["run_id"]["format"] == "uuid"
    assert {"run_id", "session_id"} <= set(response_schema["required"])
    assert operation["parameters"][0]["name"] == "session_id"
    assert operation["parameters"][0]["required"] is True
    assert operation["requestBody"]["required"] is True
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ProcessRequest"
    }
    request_schema = schema["components"]["schemas"]["ProcessRequest"]
    assert request_schema.get("required", []) == []
    assert request_schema["properties"]["message"]["anyOf"][0]["type"] == "string"
    assert request_schema["properties"]["message_id"]["anyOf"][0] == {
        "format": "uuid",
        "type": "string",
    }
    assert request_schema["description"] == ProcessRequest.__doc__
    assert request_schema["properties"]["action"]["anyOf"] == [
        {"type": "string", "enum": ["check", "generate", "qa"]},
        {"type": "null"},
    ]


def test_pool_dependency_returns_the_application_pool(redis_pool: AsyncMock) -> None:
    from starlette.requests import Request

    from edu_doc_agent.api.dependencies import get_arq_pool

    app.state.redis_pool = redis_pool
    assert get_arq_pool(Request({"type": "http", "app": app})) is redis_pool


def test_get_does_not_enqueue_a_job(client: TestClient, redis_pool: AsyncMock) -> None:
    assert client.get("/api/v1/sessions/test/process").status_code == 405
    redis_pool.enqueue_job.assert_not_awaited()
