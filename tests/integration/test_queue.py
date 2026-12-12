"""Настоящие PostgreSQL, Redis и ARQ с отдельными схемами и очередями."""

import asyncio
import importlib
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from arq import create_pool
from arq.connections import RedisSettings
from arq.constants import (
    health_check_key_suffix,
    in_progress_key_prefix,
    job_key_prefix,
    result_key_prefix,
    retry_key_prefix,
)
from arq.jobs import Job, JobStatus
from arq.worker import create_worker
from redis.asyncio import Redis
from redis.asyncio.client import Pipeline
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from edu_doc_agent import main
from edu_doc_agent.api import router
from edu_doc_agent.api.dependencies import (
    get_document_dao,
    get_file_storage,
    get_message_dao,
    get_session_run_dao,
)
from edu_doc_agent.config import Settings
from edu_doc_agent.dao import DocumentDAO, LocalFileStorage, MessageDAO, Run, SessionRunDAO
from edu_doc_agent.worker import OutputFileSpec, PendingQuestion, completed, waiting_for_input
from tests.integration.dao.support import Database
from tests.integration.worker_fakes import install_session_logic

pytestmark = pytest.mark.integration

_PROCESS_PAYLOAD = {"message": "Проверь документы"}


@pytest.fixture(autouse=True)
def queue_database(
    migrated_database: Database, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Database]:
    """API, worker и CLI используют одну собственную схему с настоящими миграциями."""
    engine = create_async_engine(migrated_database.url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    dao = SessionRunDAO(session_factory)
    message_dao = MessageDAO(session_factory)
    document_dao = DocumentDAO(session_factory)
    monkeypatch.setitem(main.app.dependency_overrides, get_session_run_dao, lambda: dao)
    monkeypatch.setitem(main.app.dependency_overrides, get_message_dao, lambda: message_dao)
    monkeypatch.setitem(main.app.dependency_overrides, get_document_dao, lambda: document_dao)
    settings = importlib.import_module("edu_doc_agent.worker.settings")
    monkeypatch.setattr(settings, "SessionRunDAO", lambda: dao)
    graph_settings = Settings(
        _env_file=None,
        database_url=migrated_database.url.render_as_string(hide_password=False),
    )
    graph_session = importlib.import_module("edu_doc_agent.orchestration.session")
    monkeypatch.setattr(graph_session, "get_settings", lambda: graph_settings)
    monkeypatch.setattr(settings, "get_settings", lambda: graph_settings)
    try:
        yield migrated_database
    finally:
        # NullPool не переносит подключения между asyncio.run разных тестов и TestClient.
        asyncio.run(engine.dispose())


def _redis_container_command(*arguments: str, missing_ok: bool = False) -> str:
    completed = subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, timeout=30, check=False
    )
    if completed.returncode:
        if missing_ok and "No such container" in completed.stderr:
            return ""
        raise RuntimeError(
            f"Redis test container command failed: {arguments!r}\n{completed.stderr}"
        )
    return completed.stdout.strip()


def _start_redis_container(name: str, port: int | None = None) -> None:
    _redis_container_command(
        "run",
        "--detach",
        "--pull=never",
        "--name",
        name,
        "--publish",
        f"127.0.0.1:{port or ''}:6379",
        "redis:7-alpine",
        "redis-server",
        "--save",
        "",
        "--appendonly",
        "no",
    )


@pytest.fixture
def managed_redis() -> Iterator[tuple[str, int]]:
    """Отдельный Redis для fault-тестов; TEST_REDIS_URL не затрагивается."""
    name = f"edu-doc-recovery-{uuid4().hex}"
    try:
        _start_redis_container(name)
        address = _redis_container_command("port", name, "6379")
        yield name, int(address.rsplit(":", 1)[1])
    finally:
        _redis_container_command("rm", "--force", name, missing_ok=True)


async def _wait_for_managed_redis(port: int) -> None:
    settings = RedisSettings(host="127.0.0.1", port=port, conn_retries=5, conn_retry_delay=1)
    probe = await asyncio.wait_for(create_pool(settings), timeout=10)
    await probe.aclose(close_connection_pool=True)


@pytest.fixture
def redis_dsn() -> str:
    dsn = os.environ.get("TEST_REDIS_URL")
    if not dsn:
        pytest.skip("нужен TEST_REDIS_URL для отдельного тестового Redis")
    return dsn


@asynccontextmanager
async def queue(redis_dsn: str, monkeypatch: pytest.MonkeyPatch):
    name = f"edu-doc-agent:test:{uuid4().hex}"
    settings = RedisSettings.from_dsn(redis_dsn)
    settings.conn_retries = 0
    settings.conn_timeout = 1
    pool = await create_pool(settings, default_queue_name=name)
    identifiers = []

    def new_run_id():
        identifier = uuid4()
        identifiers.append(str(identifier))
        return identifier

    monkeypatch.setattr(router, "uuid4", new_run_id)
    try:
        yield pool, name, identifiers
    finally:
        # Не использовать FLUSHDB/FLUSHALL, SCAN по общим префиксам или рабочую очередь.
        keys = [name, name + health_check_key_suffix]
        for identifier in identifiers:
            keys.extend(
                prefix + identifier
                for prefix in (
                    job_key_prefix,
                    result_key_prefix,
                    retry_key_prefix,
                    in_progress_key_prefix,
                )
            )
        try:
            await pool.delete(*keys)
        finally:
            await pool.aclose(close_connection_pool=True)


def test_http_to_redis_to_worker(redis_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        settings = importlib.import_module("edu_doc_agent.worker.settings")
        tasks = importlib.import_module("edu_doc_agent.worker.tasks")

        async def logic(session_id: str):
            return completed()

        install_session_logic(monkeypatch, tasks, logic)
        async with queue(redis_dsn, monkeypatch) as (pool, name, _):
            factory = AsyncMock(return_value=pool)
            monkeypatch.setattr(main, "create_pool", factory)
            monkeypatch.setattr(
                main, "get_settings", lambda: Settings(_env_file=None, redis_url=redis_dsn)
            )
            async with main.lifespan(main.app):
                factory.assert_awaited_once_with(RedisSettings.from_dsn(redis_dsn))
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test"
                ) as client:
                    response = await client.post(
                        "/api/v1/sessions/integration-session/process",
                        json=_PROCESS_PAYLOAD,
                    )
                assert response.status_code == 202
                body = response.json()
                job = Job(body["run_id"], pool, _queue_name=name)
                assert await job.status() == JobStatus.queued
                info = await job.info()
                assert info is not None
                assert info.function == "process_session_task"
                assert info.kwargs == {
                    "session_id": "integration-session",
                    "run_id": body["run_id"],
                }
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test"
                ) as client:
                    status = await client.get(
                        f"/api/v1/sessions/integration-session/runs/{body['run_id']}"
                    )
                assert status.status_code == 200
                assert status.json()["status"] == "queued"
                worker = create_worker(
                    settings.WorkerSettings,
                    redis_pool=pool,
                    queue_name=name,
                    cron_jobs=[],
                    burst=True,
                    max_burst_jobs=1,
                    poll_delay=0.01,
                    handle_signals=False,
                )
                try:
                    assert await asyncio.wait_for(worker.run_check(), timeout=5) == 1
                    assert await job.status() == JobStatus.complete
                    assert await job.result(timeout=1) == {
                        "status": "completed",
                        "session_id": "integration-session",
                        "run_id": body["run_id"],
                    }
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
                    ) as client:
                        status = await client.get(
                            f"/api/v1/sessions/integration-session/runs/{body['run_id']}"
                        )
                    assert status.status_code == 200
                    assert status.json()["status"] == "completed"
                finally:
                    await worker.close()

    asyncio.run(scenario())


def _age_reconcile_run(database: Database, run_id: str, *, attempts: int = 0) -> None:
    with database.engine.begin() as connection:
        stale = func.clock_timestamp() - timedelta(minutes=5)
        connection.execute(
            update(Run)
            .where(Run.id == UUID(run_id))
            .values(
                updated_at=stale,
                last_heartbeat_at=stale,
                reconcile_attempts=attempts,
                reconcile_pending=False,
            )
        )


@asynccontextmanager
async def _recovery_worker(pool, name: str, *, max_jobs: int):
    settings = importlib.import_module("edu_doc_agent.worker.settings")
    worker = create_worker(
        settings.WorkerSettings,
        redis_pool=pool,
        queue_name=name,
        cron_jobs=[],  # Проход Reconciler в этих сценариях вызывается явно.
        burst=True,
        max_burst_jobs=max_jobs,
        poll_delay=0.01,
        handle_signals=False,
    )
    try:
        yield worker
    finally:
        await worker.close()


async def _assert_reconciled_session_released(client, session_id: str, run_id: str, status: str):
    response = await client.get(f"/api/v1/sessions/{session_id}/runs/{run_id}")
    assert response.status_code == 200
    assert response.json()["status"] == status
    accepted = await client.post(f"/api/v1/sessions/{session_id}/process", json=_PROCESS_PAYLOAD)
    assert accepted.status_code == 202
    assert accepted.json()["run_id"] != run_id


async def _run_dialog_job(pool, queue_name: str, job_id: str) -> dict[str, str]:
    async with _recovery_worker(pool, queue_name, max_jobs=1) as worker:
        assert await asyncio.wait_for(worker.run_check(), timeout=5) == 1
        return await Job(job_id, pool, _queue_name=queue_name).result(timeout=1)


async def _start_waiting_dialog(client, pool, queue_name: str, session_url: str):
    accepted = await client.post(f"{session_url}/process", json=_PROCESS_PAYLOAD)
    assert accepted.status_code == 202
    run_id = accepted.json()["run_id"]
    assert (await _run_dialog_job(pool, queue_name, run_id))["status"] == "waiting_for_input"
    run_url = f"{session_url}/runs/{run_id}"
    status = await client.get(run_url)
    assert status.status_code == 200 and status.json()["status"] == "waiting_for_input"
    return run_id, run_url, status.json()["question"]


@pytest.mark.parametrize("committed", [False, True])
def test_reply_enqueue_failure_restores_same_question_and_retry_completes(
    redis_dsn: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, committed: bool
) -> None:
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")
    question = "Какой код направления?"
    output = b"Synthetic check report"
    storage = LocalFileStorage(tmp_path)
    monkeypatch.setitem(main.app.dependency_overrides, get_file_storage, lambda: storage)
    seen_resumes = []

    async def logic(session_id: str, *, is_resume: bool, resume_seq: int):
        if not is_resume:
            assert resume_seq == 0
            return waiting_for_input(PendingQuestion("clarification", question))
        seen_resumes.append(resume_seq)
        doc_id = uuid4()
        key = await storage.save(
            session_id=session_id, doc_id=doc_id, filename="report.md", content=output
        )
        return completed(
            reply="Проверка завершена",
            files=[
                OutputFileSpec(
                    "report.md", "text/markdown", len(output), key, "check_protocol", doc_id
                )
            ],
        )

    install_session_logic(monkeypatch, tasks, logic)

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            monkeypatch.setattr(main.app.state, "redis_pool", pool, raising=False)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                session_url = "/api/v1/sessions/reply-retry"
                run_id, run_url, pending = await _start_waiting_dialog(
                    client, pool, name, session_url
                )
                assert pending["question"] == question
                assert (
                    await client.post(f"{session_url}/process", json=_PROCESS_PAYLOAD)
                ).status_code == 409
                question_id = pending["question_id"]
                stale_job = f"{run_id}:resume:1"
                current_job = f"{run_id}:resume:2"
                identifiers.extend([stale_job, current_job])
                enqueue = pool.enqueue_job

                async def lose_response(*args, **kwargs):
                    if committed:
                        assert await enqueue(*args, **kwargs) is not None
                    raise RedisConnectionError("synthetic lost reply acknowledgement")

                with monkeypatch.context() as fault:
                    fault.setattr(pool, "enqueue_job", lose_response)
                    failed = await client.post(
                        f"{run_url}/reply", json={"question_id": question_id, "answer": "02.03.01"}
                    )
                assert failed.status_code == 503
                restored = (await client.get(session_url)).json()
                assert restored["active_run"]["question"] == pending
                assert [(m["role"], m["sequence"]) for m in restored["messages"]] == [
                    ("user", 0),
                    ("assistant", 0),
                ]

                accepted = await client.post(
                    f"{run_url}/reply", json={"question_id": question_id, "answer": "02.03.02"}
                )
                assert accepted.status_code == 202
                assert accepted.json()["run_id"] == run_id and accepted.json()["status"] == "queued"
                if committed:
                    # Гарантируем, что старую job доставят раньше корректной.
                    await pool.zadd(name, {stale_job: 1}, xx=True)
                    assert (await _run_dialog_job(pool, name, stale_job))["status"] == "skipped"
                    assert (await client.get(run_url)).json()["status"] == "queued"
                assert (await _run_dialog_job(pool, name, current_job))["status"] == "completed"
                assert seen_resumes == [2]

                final = (await client.get(run_url)).json()
                assert (final["status"], final["reply"], final["question"]) == (
                    "completed",
                    "Проверка завершена",
                    None,
                )
                (report,) = final["files"]
                assert (report["run_id"], report["filename"], report["kind"]) == (
                    run_id,
                    "report.md",
                    "check_protocol",
                )
                download = await client.get(f"{session_url}/documents/{report['id']}")
                assert download.status_code == 200 and download.content == output
                snapshot = (await client.get(session_url)).json()
                assert [(m["role"], m["sequence"], m["content"]) for m in snapshot["messages"]] == [
                    ("user", 0, _PROCESS_PAYLOAD["message"]),
                    ("assistant", 0, question),
                    ("user", 2, "02.03.02"),
                    ("assistant", 2, "Проверка завершена"),
                ]

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_reply_replay_after_worker_advances_does_not_answer_new_question(
    redis_dsn: str, queue_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")
    seen_steps = []

    async def logic(session_id: str, *, is_resume: bool, resume_seq: int):
        seen_steps.append((is_resume, resume_seq))
        # У двух последовательных вопросов даже текст может совпасть.
        return waiting_for_input(PendingQuestion("confirmation", "Подтвердить изменения?"))

    install_session_logic(monkeypatch, tasks, logic)
    monkeypatch.setattr(router, "ENQUEUE_DEADLINE_SECONDS", 5)

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            monkeypatch.setattr(main.app.state, "redis_pool", pool, raising=False)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                session_id = "reply-advanced"
                session_url = f"/api/v1/sessions/{session_id}"
                run_id, run_url, pending = await _start_waiting_dialog(
                    client, pool, name, session_url
                )
                resume_id = f"{run_id}:resume:1"
                identifiers.append(resume_id)
                enqueue = pool.enqueue_job

                async def advance_before_error(*args, **kwargs):
                    assert await enqueue(*args, **kwargs) is not None
                    assert (await _run_dialog_job(pool, name, resume_id))[
                        "status"
                    ] == "waiting_for_input"
                    raise RedisConnectionError("synthetic lost reply after worker advances")

                answer = {"question_id": pending["question_id"], "answer": "Подтвердить"}
                with monkeypatch.context() as fault:
                    fault.setattr(pool, "enqueue_job", advance_before_error)
                    failed = await client.post(f"{run_url}/reply", json=answer)
                assert failed.status_code == 503
                after = (await client.get(run_url)).json()["question"]
                assert after["question"] == pending["question"]
                assert after["question_id"] != pending["question_id"]
                replay = await client.post(f"{run_url}/reply", json=answer)
                assert replay.status_code == 409
                assert seen_steps == [(False, 0), (True, 1)]
                assert await pool.zcard(name) == 0
                snapshot = (await client.get(session_url)).json()
                assert snapshot["active_run"]["question"] == after
                assert [(m["role"], m["sequence"]) for m in snapshot["messages"]] == [
                    ("user", 0),
                    ("assistant", 0),
                    ("user", 1),
                    ("assistant", 1),
                ]

                _age_reconcile_run(queue_database, run_id)
                dao = main.app.dependency_overrides[get_session_run_dao]()
                reconciler = tasks.RunReconciler(dao=dao, redis=pool)
                assert (await reconciler.reconcile()).enqueued_count == 0
                assert (await client.get(run_url)).json()["question"] == after

                cancelled = await client.post(f"{run_url}/cancel")
                assert cancelled.status_code == 200
                assert (
                    cancelled.json()["status"] == "cancelled"
                    and cancelled.json()["question"] is None
                )
                accepted = await client.post(f"{session_url}/process", json=_PROCESS_PAYLOAD)
                assert accepted.status_code == 202 and accepted.json()["run_id"] != run_id

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("lost_status", ["queued", "running"])
def test_reconciler_recovers_resume_step_through_real_arq(
    redis_dsn: str, queue_database: Database, monkeypatch: pytest.MonkeyPatch, lost_status: str
) -> None:
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")
    seen_resumes = []

    async def logic(session_id: str, **context):
        if not context:
            return waiting_for_input(PendingQuestion("missing_data", "Добавьте сведения."))
        assert context["is_resume"] is True
        seen_resumes.append(context["resume_seq"])
        return completed("Возобновление завершено")

    install_session_logic(monkeypatch, tasks, logic)

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            monkeypatch.setattr(main.app.state, "redis_pool", pool, raising=False)
            dao = main.app.dependency_overrides[get_session_run_dao]()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                session_url = f"/api/v1/sessions/recover-resume-{lost_status}"
                run_id, run_url, pending = await _start_waiting_dialog(
                    client, pool, name, session_url
                )
                accepted = await client.post(
                    f"{run_url}/reply",
                    json={"question_id": pending["question_id"], "answer": "Есть"},
                )
                assert accepted.status_code == 202
                original_job = f"{run_id}:resume:1"
                recovery_job = f"{run_id}:resume:1:reconcile:1"
                identifiers.extend([original_job, recovery_job])
                if lost_status == "running":
                    assert (
                        await dao.claim_run_for_execution(UUID(run_id), expected_resume_seq=1) == 0
                    )
                assert await pool.zrem(name, original_job) == 1
                await pool.delete(job_key_prefix + original_job)
                _age_reconcile_run(queue_database, run_id)
                reconciler = tasks.RunReconciler(dao=dao, redis=pool)
                result = await reconciler.reconcile()
                assert (result.enqueued_count, result.failed_count) == (1, 0)
                job = await Job(recovery_job, pool, _queue_name=name).info()
                assert job is not None
                assert job.kwargs["expected_reconcile_attempts"] == 1
                assert job.kwargs["is_resume"] is True and job.kwargs["resume_seq"] == 1
                assert (await _run_dialog_job(pool, name, recovery_job))["status"] == "completed"
                assert seen_resumes == [1]
                assert (await client.get(run_url)).json()["reply"] == "Возобновление завершено"

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_cancel_queued_run_skips_job_and_running_worker_stops(
    redis_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")

    async def scenario() -> None:
        started = asyncio.Event()
        finish = asyncio.Event()

        async def logic(session_id: str):
            started.set()
            await finish.wait()
            return completed()

        install_session_logic(monkeypatch, tasks, logic)
        async with queue(redis_dsn, monkeypatch) as (pool, name, _):
            monkeypatch.setattr(main.app.state, "redis_pool", pool, raising=False)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                session_url = "/api/v1/sessions/cancel-queued"
                queued = await client.post(f"{session_url}/process", json=_PROCESS_PAYLOAD)
                assert queued.status_code == 202
                run_id = queued.json()["run_id"]
                run_url = f"{session_url}/runs/{run_id}"
                cancelled = await client.post(f"{run_url}/cancel")
                assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
                repeated = await client.post(f"{run_url}/cancel")
                assert repeated.status_code == 200
                assert (
                    repeated.json()["cancel_requested_at"]
                    == cancelled.json()["cancel_requested_at"]
                )
                assert (await _run_dialog_job(pool, name, run_id))["status"] == "skipped"
                assert not started.is_set()

                next_run = await client.post(f"{session_url}/process", json=_PROCESS_PAYLOAD)
                assert next_run.status_code == 202
                next_id = next_run.json()["run_id"]
                assert next_id != run_id
                next_url = f"{session_url}/runs/{next_id}"
                async with asyncio.TaskGroup() as jobs:
                    job = jobs.create_task(_run_dialog_job(pool, name, next_id))
                    try:
                        await asyncio.wait_for(started.wait(), timeout=3)
                        requested = await client.post(f"{next_url}/cancel")
                        assert requested.status_code == 200
                        assert requested.json()["status"] == "running"
                        assert requested.json()["cancel_requested_at"]
                        assert (await job)["status"] == "cancelled"
                    finally:
                        finish.set()
                assert (await client.get(next_url)).json()["status"] == "cancelled"

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_reconciler_recovers_stale_running_through_real_arq(
    redis_dsn: str, queue_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")
    logic = AsyncMock(return_value=None)
    install_session_logic(monkeypatch, tasks, logic)

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            main.app.state.redis_pool = pool
            dao = main.app.dependency_overrides[get_session_run_dao]()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                url = "/api/v1/sessions/stale-running/process"
                first = await client.post(url, json=_PROCESS_PAYLOAD)
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                assert await dao.claim_run_for_execution(UUID(run_id)) == 0
                _age_reconcile_run(queue_database, run_id)
                recovery_id = f"{run_id}:reconcile:1"
                identifiers.append(recovery_id)
                report = await reconciler_class(dao=dao, redis=pool).reconcile()
                assert (report.requeued_count, report.enqueued_count) == (1, 1)
                assert (await client.post(url, json=_PROCESS_PAYLOAD)).status_code == 409
                async with _recovery_worker(pool, name, max_jobs=2) as worker:
                    await asyncio.wait_for(worker.async_run(), timeout=5)
                    assert (await Job(run_id, pool, _queue_name=name).result(timeout=1))[
                        "status"
                    ] == "skipped"
                    assert (await Job(recovery_id, pool, _queue_name=name).result(timeout=1))[
                        "status"
                    ] == "completed"
                    logic.assert_awaited_once_with("stale-running")
                    await _assert_reconciled_session_released(
                        client, "stale-running", run_id, "completed"
                    )

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_reconciler_recovers_lost_queued_through_real_arq(
    redis_dsn: str, queue_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")
    logic = AsyncMock(return_value=None)
    install_session_logic(monkeypatch, tasks, logic)

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            main.app.state.redis_pool = pool
            dao = main.app.dependency_overrides[get_session_run_dao]()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                url = "/api/v1/sessions/lost-queued/process"
                first = await client.post(url, json=_PROCESS_PAYLOAD)
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                await pool.zrem(name, run_id)
                await pool.delete(job_key_prefix + run_id)
                _age_reconcile_run(queue_database, run_id)
                recovery_id = f"{run_id}:reconcile:1"
                identifiers.append(recovery_id)
                assert (await client.post(url, json=_PROCESS_PAYLOAD)).status_code == 409
                report = await reconciler_class(dao=dao, redis=pool).reconcile()
                assert (report.failed_count, report.enqueued_count) == (0, 1)
                assert await pool.zrange(name, 0, -1) == [recovery_id.encode()]
                async with _recovery_worker(pool, name, max_jobs=1) as worker:
                    await asyncio.wait_for(worker.async_run(), timeout=5)
                    logic.assert_awaited_once_with("lost-queued")
                    await _assert_reconciled_session_released(
                        client, "lost-queued", run_id, "completed"
                    )

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("status", ["running", "queued"])
def test_reconciler_exhausted_limit_fails_and_allows_new_http_post(
    redis_dsn: str, queue_database: Database, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, _):
            main.app.state.redis_pool = pool
            dao = main.app.dependency_overrides[get_session_run_dao]()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                session_id = f"exhausted-{status}"
                url = f"/api/v1/sessions/{session_id}/process"
                first = await client.post(url, json=_PROCESS_PAYLOAD)
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                if status == "running":
                    assert await dao.claim_run_for_execution(UUID(run_id)) == 0
                await pool.zrem(name, run_id)
                await pool.delete(job_key_prefix + run_id)
                _age_reconcile_run(queue_database, run_id, attempts=3)
                assert (await client.post(url, json=_PROCESS_PAYLOAD)).status_code == 409
                report = await reconciler_class(dao=dao, redis=pool).reconcile()
                assert (report.failed_count, report.requeued_count, report.enqueued_count) == (
                    1,
                    0,
                    0,
                )
                assert await pool.zcard(name) == 0
                await _assert_reconciled_session_released(client, session_id, run_id, "failed")

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("committed", [False, True])
def test_reconciler_unknown_redis_write_outcome_preserves_generation_and_executes_once(
    redis_dsn: str, queue_database: Database, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")
    logic = AsyncMock(return_value=None)
    install_session_logic(monkeypatch, tasks, logic)

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            main.app.state.redis_pool = pool
            dao = main.app.dependency_overrides[get_session_run_dao]()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                first = await client.post(
                    "/api/v1/sessions/unknown-write/process",
                    json=_PROCESS_PAYLOAD,
                )
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                await pool.zrem(name, run_id)
                await pool.delete(job_key_prefix + run_id)
                _age_reconcile_run(queue_database, run_id)
                recovery_id = f"{run_id}:reconcile:1"
                identifiers.append(recovery_id)
                enqueue = pool.enqueue_job

                async def lose_response(*args, **kwargs):
                    if committed:
                        # Запись в настоящем Redis состоялась; её ответ потерян.
                        assert await enqueue(*args, **kwargs) is not None
                    raise RedisConnectionError("synthetic lost enqueue response")

                reconciler = reconciler_class(dao=dao, redis=pool, stale_queued_seconds=0)
                with monkeypatch.context() as fault:
                    fault.setattr(pool, "enqueue_job", lose_response)
                    await reconciler.reconcile()
                pending = await dao.get_run("unknown-write", UUID(run_id))
                assert pending is not None and pending.reconcile_pending
                assert (await pool.zscore(name, recovery_id) is not None) == committed

                await reconciler.reconcile()
                stored = await dao.get_run("unknown-write", UUID(run_id))
                assert stored is not None
                assert (stored.reconcile_attempts, stored.reconcile_pending) == (1, False)
                assert await pool.zrange(name, 0, -1) == [recovery_id.encode()]
                async with _recovery_worker(pool, name, max_jobs=1) as worker:
                    await asyncio.wait_for(worker.async_run(), timeout=5)
                    logic.assert_awaited_once_with("unknown-write")
                    await _assert_reconciled_session_released(
                        client, "unknown-write", run_id, "completed"
                    )

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_saved_arq_failure_confirms_delivery_and_allows_recovery(
    redis_dsn: str, queue_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")
    logic = AsyncMock(return_value=None)
    install_session_logic(monkeypatch, tasks, logic)

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            main.app.state.redis_pool = pool
            dao = main.app.dependency_overrides[get_session_run_dao]()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                first = await client.post(
                    "/api/v1/sessions/saved-failure/process",
                    json=_PROCESS_PAYLOAD,
                )
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                await pool.zrem(name, run_id)
                await pool.delete(job_key_prefix + run_id)
                _age_reconcile_run(queue_database, run_id)
                recovery_id = f"{run_id}:reconcile:1"
                identifiers.extend([recovery_id, f"{run_id}:reconcile:2"])
                enqueue = pool.enqueue_job

                async def lose_response(*args, **kwargs):
                    assert await enqueue(*args, **kwargs) is not None
                    raise RedisConnectionError("synthetic lost response")

                reconciler = reconciler_class(dao=dao, redis=pool, stale_queued_seconds=0)
                with monkeypatch.context() as fault:
                    fault.setattr(pool, "enqueue_job", lose_response)
                    await reconciler.reconcile()
                with monkeypatch.context() as fault:
                    fault.setattr(
                        dao,
                        "claim_run_for_execution",
                        AsyncMock(side_effect=RuntimeError("synthetic claim failure")),
                    )
                    async with _recovery_worker(pool, name, max_jobs=1) as worker:
                        await asyncio.wait_for(worker.async_run(), timeout=5)
                        assert worker.jobs_failed == 1
                result = await Job(recovery_id, pool, _queue_name=name).result_info()
                assert result is not None and not result.success
                assert await pool.zscore(name, recovery_id) is None
                logic.assert_not_awaited()
                assert (
                    await enqueue("process_session_task", _job_id=recovery_id, _queue_name=name)
                    is None
                )

                report = await reconciler.reconcile()
                assert report.enqueued_count == 1
                stored = await dao.get_run("saved-failure", UUID(run_id))
                assert (stored.reconcile_attempts, stored.reconcile_pending) == (1, False)
                report = await reconciler.reconcile()
                assert report.enqueued_count == 1
                async with _recovery_worker(pool, name, max_jobs=1) as worker:
                    await asyncio.wait_for(worker.async_run(), timeout=5)
                logic.assert_awaited_once_with("saved-failure")
                await _assert_reconciled_session_released(
                    client, "saved-failure", run_id, "completed"
                )

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_reconciler_returning_old_runner_cannot_modify_the_recovered_owner(
    redis_dsn: str, queue_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler
    runner_class = importlib.import_module("edu_doc_agent.worker.runner").SessionRunner
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            main.app.state.redis_pool = pool
            dao = main.app.dependency_overrides[get_session_run_dao]()
            old_started, old_resume = asyncio.Event(), asyncio.Event()
            new_started, new_finish = asyncio.Event(), asyncio.Event()

            async def old_logic(session_id):
                old_started.set()
                await old_resume.wait()

            async def new_logic(session_id):
                new_started.set()
                await new_finish.wait()

            install_session_logic(monkeypatch, tasks, new_logic)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                url = "/api/v1/sessions/returning-worker/process"
                first = await client.post(url, json=_PROCESS_PAYLOAD)
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                # Старый процесс вернётся из паузы с поколением 0 без свежего heartbeat.
                old_task = asyncio.create_task(
                    runner_class(dao, heartbeat_interval=None).execute(
                        "returning-worker", run_id, old_logic
                    )
                )
                try:
                    await asyncio.wait_for(old_started.wait(), timeout=5)
                    _age_reconcile_run(queue_database, run_id)
                    identifiers.append(f"{run_id}:reconcile:1")
                    await reconciler_class(dao=dao, redis=pool).reconcile()
                    async with _recovery_worker(pool, name, max_jobs=2) as worker:
                        current_worker = asyncio.create_task(worker.async_run())
                        try:
                            await asyncio.wait_for(new_started.wait(), timeout=5)
                            old_resume.set()
                            assert (await asyncio.wait_for(old_task, timeout=5))[
                                "status"
                            ] == "conflict"
                            assert not await dao.touch_heartbeat(
                                UUID(run_id), expected_reconcile_attempts=0
                            )
                            assert not await dao.mark_run_failed(
                                UUID(run_id), expected_reconcile_attempts=0
                            )
                            assert not await dao.requeue_running_run(
                                UUID(run_id), expected_reconcile_attempts=0
                            )
                            current = await dao.get_run("returning-worker", UUID(run_id))
                            assert current is not None
                            assert (current.status, current.reconcile_attempts) == ("running", 1)
                            assert (
                                await client.post(url, json=_PROCESS_PAYLOAD)
                            ).status_code == 409
                            new_finish.set()
                            await asyncio.wait_for(current_worker, timeout=5)
                            await _assert_reconciled_session_released(
                                client, "returning-worker", run_id, "completed"
                            )
                        finally:
                            current_worker.cancel()
                            await asyncio.gather(current_worker, return_exceptions=True)
                finally:
                    old_task.cancel()
                    await asyncio.gather(old_task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), timeout=20))


def test_local_api_and_arq_cli_process_a_session(
    redis_dsn: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, queue_database: Database
) -> None:
    """Реальные отдельные процессы Uvicorn/ARQ, localhost HTTP и Redis."""

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            # Сохраняем точки входа приложения; меняется только имя тестовой очереди.
            (tmp_path / "local_api.py").write_text(
                "from functools import partial\n"
                "from arq import create_pool\n"
                "from edu_doc_agent import main\n"
                f"main.create_pool = partial(create_pool, default_queue_name={name!r})\n"
                "app = main.app\n"
            )
            worker_source = """\
import edu_doc_agent.worker.settings as settings
from edu_doc_agent.llm import FakeChatModel
from edu_doc_agent.orchestration.deps import GraphDeps
from langchain_core.messages import AIMessage
from langgraph.store.memory import InMemoryStore

def fake_model(role):
    if role == "orchestrator":
        call = {"name": "OrchestratorDecision", "args": {"kind": "question"}, "id": "route"}
    else:
        args = {"answer": "Детерминированный ответ графа"}
        call = {"name": "QAAnswer", "args": args, "id": "answer"}
    return FakeChatModel(messages=iter([AIMessage(content="", tool_calls=[call])]))

settings.default_deps = lambda store, storage=None: GraphDeps(
    models=fake_model, store=store or InMemoryStore(), storage=storage
)
WorkerSettings = settings.WorkerSettings
WorkerSettings.queue_name = __QUEUE__
""".replace("__QUEUE__", repr(name))
            (tmp_path / "local_worker.py").write_text(worker_source)
            environment = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONDONTWRITEBYTECODE": "1",
                "REDIS_URL": redis_dsn,
                "LOG_LEVEL": "INFO",
                "DATABASE_URL": queue_database.url.render_as_string(hide_password=False),
                "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            }
            setup_tables = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "edu_doc_agent.orchestration.init_db",
                ],
                cwd=tmp_path,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert setup_tables.returncode == 0, setup_tables.stdout + setup_tables.stderr
            processes = []
            api_log = tmp_path / "api.log"
            worker_log = tmp_path / "worker.log"
            with api_log.open("w") as api_output, worker_log.open("w") as worker_output:
                try:
                    processes.append(
                        subprocess.Popen(
                            [
                                sys.executable,
                                "-B",
                                "-m",
                                "uvicorn",
                                "local_api:app",
                                "--host",
                                "127.0.0.1",
                                "--port",
                                "0",
                            ],
                            cwd=tmp_path,
                            env=environment,
                            stdout=api_output,
                            stderr=subprocess.STDOUT,
                        )
                    )
                    processes.append(
                        subprocess.Popen(
                            [sys.executable, "-B", "-m", "arq", "local_worker.WorkerSettings"],
                            cwd=tmp_path,
                            env=environment,
                            stdout=worker_output,
                            stderr=subprocess.STDOUT,
                        )
                    )
                    async with asyncio.timeout(15):
                        while True:
                            if any(process.poll() is not None for process in processes):
                                raise RuntimeError("Local API or worker exited before the smoke")
                            address = re.search(r"http://127\.0\.0\.1:(\d+)", api_log.read_text())
                            if address:
                                break
                            await asyncio.sleep(0.05)
                    async with httpx.AsyncClient(
                        base_url=f"http://127.0.0.1:{address[1]}", trust_env=False
                    ) as client:
                        assert (await client.get("/health")).status_code == 200
                        assert (await client.get("/docs")).status_code == 200
                        response = await client.post(
                            "/api/v1/sessions/local-synthetic/process",
                            json=_PROCESS_PAYLOAD,
                        )
                    assert response.status_code == 202
                    body = response.json()
                    identifiers.append(body["run_id"])
                    result = await Job(body["run_id"], pool, _queue_name=name).result(
                        timeout=15, poll_delay=0.05
                    )
                    assert result == {
                        "status": "completed",
                        "session_id": "local-synthetic",
                        "run_id": body["run_id"],
                    }
                    message_dao = main.app.dependency_overrides[get_message_dao]()
                    assert (
                        await message_dao.get_message_content(
                            session_id="local-synthetic",
                            run_id=UUID(body["run_id"]),
                            role="assistant",
                            sequence=0,
                        )
                        == "Детерминированный ответ графа"
                    )
                    assert body["run_id"] in worker_log.read_text()
                    assert all(process.poll() is None for process in processes)
                finally:
                    for process in processes:
                        process.terminate()
                    for process in processes:
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)

    asyncio.run(scenario())


@pytest.mark.pr_review
@pytest.mark.parametrize(
    ("session_names", "expected_statuses"),
    [
        pytest.param(("first", "second"), [202, 202], id="different-sessions"),
    ],
)
def test_concurrent_requests_for_different_sessions(
    redis_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    session_names: tuple[str, str],
    expected_statuses: list[int],
) -> None:
    """Конкурентные запросы разных сессий создают отдельные задания."""

    async def scenario() -> None:
        suffix = uuid4().hex
        session_ids = [f"synthetic-{name}-{suffix}" for name in session_names]
        async with queue(redis_dsn, monkeypatch) as (pool, name, _):
            main.app.state.redis_pool = pool
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                ready = asyncio.Barrier(2)

                async def post(session_id: str) -> httpx.Response:
                    # Оба запроса готовы до начала обработки, без произвольных sleep.
                    await ready.wait()
                    return await client.post(
                        f"/api/v1/sessions/{session_id}/process",
                        json=_PROCESS_PAYLOAD,
                    )

                responses = await asyncio.wait_for(
                    asyncio.gather(*(post(session_id) for session_id in session_ids)), timeout=10
                )

            # Worker не запущен: очередь отражает все принятые задачи.
            queued_ids = {value.decode() for value in await pool.zrange(name, 0, -1)}
            actual_statuses = sorted(response.status_code for response in responses)
            assert actual_statuses == expected_statuses, (
                f"statuses={actual_statuses}, queued_jobs={len(queued_ids)}"
            )
            accepted = [response for response in responses if response.status_code == 202]
            run_ids = {response.json()["run_id"] for response in accepted}
            assert len(run_ids) == expected_statuses.count(202)
            assert queued_ids == run_ids

            for session_id, response in zip(session_ids, responses, strict=True):
                body = response.json()
                assert body["session_id"] == session_id
                assert body["status"] == "queued"
                job = await Job(body["run_id"], pool, _queue_name=name).info()
                assert job is not None
                assert job.kwargs == {"session_id": session_id, "run_id": body["run_id"]}

    asyncio.run(scenario())


@pytest.mark.parametrize("outage", ["stopped", "paused"])
def test_redis_recovers_after_outage_with_the_same_api_pool(
    managed_redis: tuple[str, int], monkeypatch: pytest.MonkeyPatch, outage: str
) -> None:
    """503 при отказе/молчании Redis и 202 после восстановления на том же адресе."""
    container, port = managed_redis

    async def scenario() -> None:
        await _wait_for_managed_redis(port)
        dsn = f"redis://127.0.0.1:{port}/15"
        async with queue(dsn, monkeypatch) as (pool, name, _):
            main.app.state.redis_pool = pool
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                before = await client.post(
                    "/api/v1/sessions/before-outage/process",
                    json=_PROCESS_PAYLOAD,
                )
                assert before.status_code == 202
                before_info = await Job(before.json()["run_id"], pool, _queue_name=name).info()
                assert before_info is not None

                if outage == "paused":
                    _redis_container_command("pause", container)
                else:
                    _redis_container_command("stop", "--timeout", "1", container)
                try:
                    assert (await client.get("/health")).status_code == 200
                    failed = await asyncio.wait_for(
                        client.post(
                            "/api/v1/sessions/during-outage/process",
                            json=_PROCESS_PAYLOAD,
                        ),
                        timeout=5,
                    )
                    assert failed.status_code == 503
                    assert set(failed.json()) == {"detail"}
                    assert isinstance(failed.json()["detail"], str) and failed.json()["detail"]
                finally:
                    if outage == "paused":
                        _redis_container_command("unpause", container)
                    else:
                        _redis_container_command("rm", container)
                        _start_redis_container(container, port)

                await _wait_for_managed_redis(port)
                after = await client.post(
                    "/api/v1/sessions/after-outage/process",
                    json=_PROCESS_PAYLOAD,
                )
                assert after.status_code == 202
                assert main.app.state.redis_pool is pool
                assert after.json()["run_id"] != before.json()["run_id"]
                after_info = await Job(after.json()["run_id"], pool, _queue_name=name).info()
                assert after_info is not None
                assert after_info.kwargs == {
                    "session_id": "after-outage",
                    "run_id": after.json()["run_id"],
                }
                # После timeout результат записи неизвестен: не требуем отсутствия
                # задания during-outage, которое Redis мог успеть принять.

    asyncio.run(scenario())


@pytest.mark.pr_review
def test_enqueue_deadline_holds_when_redis_hangs_after_watch(
    managed_redis: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redis замолкает после настоящего WATCH; cleanup не продлевает HTTP-дедлайн."""
    _, port = managed_redis
    pause_ms = 6000
    max_response_seconds = 3.0  # дедлайн постановки 2.0 + запас

    async def scenario() -> None:
        await _wait_for_managed_redis(port)
        dsn = f"redis://127.0.0.1:{port}/15"
        admin = Redis.from_url(dsn)
        injected: list[bool] = []
        original_exists = Pipeline.exists

        async def exists_after_pause(self, *args, **kwargs):
            # WATCH уже выполнен; замораживаем Redis один раз, до первого EXISTS.
            assert self.watching
            if not injected:
                injected.append(True)
                await admin.execute_command("CLIENT", "PAUSE", pause_ms, "ALL")
            return await original_exists(self, *args, **kwargs)

        try:
            async with queue(dsn, monkeypatch) as (pool, _, _):
                main.app.state.redis_pool = pool
                monkeypatch.setattr(Pipeline, "exists", exists_after_pause)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test"
                ) as client:
                    started = time.monotonic()
                    response = await client.post(
                        "/api/v1/sessions/hang-after-watch/process",
                        json=_PROCESS_PAYLOAD,
                    )
                    elapsed = time.monotonic() - started

                assert injected, "пауза не была внедрена: тест не проверил нужный этап"
                assert response.status_code == 503
                assert set(response.json()) == {"detail"}
                assert elapsed < max_response_seconds, (
                    f"503 пришёл через {elapsed:.2f}s: очистка pipeline "
                    f"продлила запрос сверх дедлайна"
                )
        finally:
            # Закрытие (в том числе cleanup очереди выше) дождётся конца паузы.
            await admin.aclose()

    asyncio.run(scenario())


@pytest.mark.pr_review
def test_session_can_retry_after_enqueue_times_out_before_exec(
    redis_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """До EXEC задание не записано; после восстановления возможна подтверждённая постановка."""
    session_id = "timeout-before-exec"
    url = f"/api/v1/sessions/{session_id}/process"

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, _):
            main.app.state.redis_pool = pool
            watch_reached = asyncio.Event()

            async def wait_before_exec(pipeline: Pipeline, *args, **kwargs) -> None:
                assert pipeline.watching
                watch_reached.set()
                await asyncio.Event().wait()

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                with monkeypatch.context() as fault:
                    fault.setattr(Pipeline, "exists", wait_before_exec)
                    first = await asyncio.wait_for(
                        client.post(url, json=_PROCESS_PAYLOAD), timeout=5
                    )
                assert watch_reached.is_set()
                assert first.status_code == 503
                assert await pool.zcard(name) == 0
                retry = await client.post(url, json=_PROCESS_PAYLOAD)

            assert retry.status_code == 202, retry.text
            assert await pool.zrange(name, 0, -1) == [retry.json()["run_id"].encode()]

    asyncio.run(scenario())


@pytest.mark.pr_review
@pytest.mark.parametrize("failure", ["before-exec", "after-exec", "after-exec-timeout"])
def test_pipeline_failure_does_not_blindly_retry_enqueue(
    redis_dsn: str, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Настоящие redis-py/ARQ обрабатывают обрыв WATCH-транзакции внутри pipeline."""
    session_id = "lost-enqueue-confirmation"

    async def scenario() -> None:
        async with queue(redis_dsn, monkeypatch) as (pool, name, identifiers):
            main.app.state.redis_pool = pool
            watch = Pipeline.watch
            execute_transaction = Pipeline._execute_transaction
            parse_response = Pipeline.parse_response
            watched, attempts, injected = [], [], []

            async def watch_once(pipeline, *keys):
                watched.append(keys)
                return await watch(pipeline, *keys)

            async def fail_before_exec(pipeline, connection, commands, raise_on_error):
                assert pipeline.watching
                attempts.append(True)
                if failure == "before-exec":
                    injected.append(True)
                    raise RedisConnectionError("synthetic disconnect before MULTI/EXEC")
                return await execute_transaction(pipeline, connection, commands, raise_on_error)

            async def lose_exec_response(pipeline, connection, command_name, **options):
                response = await parse_response(pipeline, connection, command_name, **options)
                if command_name == "_" and isinstance(response, list):
                    # MULTI/QUEUED уже прочитаны, EXEC реально выполнен. Теряем
                    # его ответ до сброса watching в _execute_transaction().
                    assert pipeline.watching
                    assert len(response) == len(pipeline.command_stack) == 2
                    injected.append(True)
                    if failure == "after-exec-timeout":
                        await asyncio.Event().wait()
                    raise RedisConnectionError("synthetic disconnect after EXEC committed")
                return response

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                with monkeypatch.context() as fault:
                    # enqueue_job() не подменяем: redis-py сам превращает обрыв
                    # в WatchError, а ARQ сам возвращает None. WATCH считает
                    # каждую попытку, включая повтор с уже существующим job_id.
                    fault.setattr(Pipeline, "watch", watch_once)
                    fault.setattr(Pipeline, "_execute_transaction", fail_before_exec)
                    fault.setattr(Pipeline, "parse_response", lose_exec_response)
                    response = await asyncio.wait_for(
                        client.post(
                            f"/api/v1/sessions/{session_id}/process",
                            json=_PROCESS_PAYLOAD,
                        ),
                        timeout=5,
                    )
            assert response.status_code == 503
            assert set(response.json()) == {"detail"}
            assert len(identifiers) == len(attempts) == len(injected) == 1
            run_id = identifiers[0]
            assert watched == [(job_key_prefix + run_id,)]
            queued_ids = await pool.zrange(name, 0, -1)
            if failure == "before-exec":
                assert queued_ids == []
                assert not await pool.exists(job_key_prefix + run_id)
            else:
                assert queued_ids == [run_id.encode()]
                info = await Job(run_id, pool, _queue_name=name).info()
                assert info is not None
                assert info.kwargs == {"session_id": session_id, "run_id": run_id}

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["task-error", "max-tries", "expired"])
def test_arq_records_terminal_failure(
    redis_dsn: str, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Включая исходы ARQ, при которых coroutine задачи вообще не вызывается."""
    session_id = f"terminal-{failure}"
    url = f"/api/v1/sessions/{session_id}/process"

    async def scenario() -> None:
        settings = importlib.import_module("edu_doc_agent.worker.settings")
        tasks = importlib.import_module("edu_doc_agent.worker.tasks")

        async def fail_logic(session_id: str):
            raise RuntimeError("synthetic task error")

        if failure == "task-error":
            install_session_logic(monkeypatch, tasks, fail_logic)
        async with queue(redis_dsn, monkeypatch) as (pool, name, _):
            main.app.state.redis_pool = pool
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                first = await client.post(url, json=_PROCESS_PAYLOAD)
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                if failure == "expired":
                    # Моделируем истечение payload, не меняя членство в очереди.
                    await pool.delete(job_key_prefix + run_id)
                worker = create_worker(
                    settings.WorkerSettings,
                    redis_pool=pool,
                    queue_name=name,
                    cron_jobs=[],
                    burst=True,
                    max_burst_jobs=1,
                    max_tries=0 if failure == "max-tries" else 3,
                    poll_delay=0.01,
                    handle_signals=False,
                )
                try:
                    await asyncio.wait_for(worker.async_run(), timeout=5)
                    assert worker.jobs_failed == 1
                    info = await Job(run_id, pool, _queue_name=name).result_info()
                    assert info is not None and not info.success
                    assert await pool.zcard(name) == 0
                finally:
                    await worker.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("job_try", [1, 2])
def test_arq_timeout_fails_run_and_allows_a_new_post(
    redis_dsn: str, monkeypatch: pytest.MonkeyPatch, job_try: int
) -> None:
    """Окончательный TimeoutError настоящего ARQ освобождает активный слот в PostgreSQL."""

    async def scenario() -> None:
        settings = importlib.import_module("edu_doc_agent.worker.settings")
        tasks = importlib.import_module("edu_doc_agent.worker.tasks")
        started = asyncio.Event()

        async def wait_for_timeout(session_id: str) -> None:
            started.set()
            await asyncio.Event().wait()

        install_session_logic(monkeypatch, tasks, wait_for_timeout)
        # Меняется единственная настройка, из которой ARQ и hook старта берут бюджет.
        # Внутренний execution_timeout Runner не используется.
        monkeypatch.setattr(settings.WorkerSettings, "job_timeout", 0.2)
        async with queue(redis_dsn, monkeypatch) as (pool, name, _):
            main.app.state.redis_pool = pool
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                url = "/api/v1/sessions/arq-timeout-session/process"
                first = await client.post(url, json=_PROCESS_PAYLOAD)
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                if job_try > 1:
                    await pool.set(retry_key_prefix + run_id, job_try - 1)
                # Здесь проверяется таймаут одной job; стартовый cron добавляет
                # отдельную задачу, которая не входит в max_burst_jobs=1.
                worker = create_worker(
                    settings.WorkerSettings,
                    redis_pool=pool,
                    queue_name=name,
                    cron_jobs=[],
                    burst=True,
                    max_burst_jobs=1,
                    poll_delay=0.01,
                    handle_signals=False,
                )
                try:
                    await asyncio.wait_for(worker.async_run(), timeout=5)
                    assert started.is_set()
                    assert worker.jobs_failed == 1 and worker.jobs_retried == 0
                    job = Job(run_id, pool, _queue_name=name)
                    info = await job.result_info()
                    assert info is not None and not info.success
                    assert info.job_try == job_try and isinstance(info.result, TimeoutError)
                    assert await job.status() == JobStatus.complete
                    assert await pool.zcard(name) == 0
                    status = await client.get(f"/api/v1/sessions/arq-timeout-session/runs/{run_id}")
                    assert status.status_code == 200 and status.json()["status"] == "failed"
                    retry = await client.post(url, json=_PROCESS_PAYLOAD)
                    assert retry.status_code == 202
                    assert retry.json()["run_id"] != run_id
                finally:
                    await worker.close()

    asyncio.run(scenario())


@pytest.mark.pr_review
def test_worker_shutdown_leaves_job_queued_for_retry(
    redis_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Штатная остановка worker оставляет задание ARQ для retry с тем же ID."""
    session_id = "worker-shutdown-retry"
    url = f"/api/v1/sessions/{session_id}/process"

    async def scenario() -> None:
        settings = importlib.import_module("edu_doc_agent.worker.settings")
        tasks = importlib.import_module("edu_doc_agent.worker.tasks")
        started = asyncio.Event()
        calls = 0

        async def wait_for_shutdown(session_id: str):
            nonlocal calls
            calls += 1
            if calls > 1:
                return completed()
            started.set()
            await asyncio.Event().wait()

        install_session_logic(monkeypatch, tasks, wait_for_shutdown)
        async with queue(redis_dsn, monkeypatch) as (pool, name, _):
            main.app.state.redis_pool = pool
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                first = await client.post(url, json=_PROCESS_PAYLOAD)
                assert first.status_code == 202
                run_id = first.json()["run_id"]
                job = Job(run_id, pool, _queue_name=name)
                # Счётчики и очередь должны отражать только эту job,
                # без фонового cron при остановке и повторном запуске.
                worker = create_worker(
                    settings.WorkerSettings,
                    redis_pool=pool,
                    queue_name=name,
                    cron_jobs=[],
                    poll_delay=0.01,
                    handle_signals=False,
                )
                running = asyncio.create_task(worker.async_run())
                try:
                    await asyncio.wait_for(started.wait(), timeout=5)
                    worker.handle_sig(signal.SIGTERM)
                    with suppress(asyncio.CancelledError):
                        await running
                    await asyncio.wait_for(asyncio.gather(*worker.tasks.values()), timeout=5)
                    assert worker.jobs_retried == 1
                    assert await job.status() == JobStatus.queued
                    assert await pool.zrange(name, 0, -1) == [run_id.encode()]
                    status_url = f"/api/v1/sessions/{session_id}/runs/{run_id}"
                    status = await client.get(status_url)
                    assert status.status_code == 200 and status.json()["status"] == "queued"

                    # Новый worker должен выполнить тот же run, а не пропустить
                    # его из-за оставшегося в PostgreSQL статуса running.
                    retry_worker = create_worker(
                        settings.WorkerSettings,
                        redis_pool=pool,
                        queue_name=name,
                        cron_jobs=[],
                        burst=True,
                        max_burst_jobs=1,
                        poll_delay=0.01,
                        handle_signals=False,
                    )
                    try:
                        await asyncio.wait_for(retry_worker.async_run(), timeout=5)
                        assert retry_worker.jobs_complete == 1
                        result = await job.result(timeout=1)
                        assert result == {
                            "status": "completed",
                            "session_id": session_id,
                            "run_id": run_id,
                        }
                        assert (await client.get(status_url)).json()["status"] == "completed"
                    finally:
                        await retry_worker.close()
                finally:
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
                    await worker.close()

    asyncio.run(scenario())
