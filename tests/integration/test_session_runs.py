"""Матрица #36: HTTP и Runner используют каноническое состояние настоящего PostgreSQL."""

import asyncio
import importlib
from collections.abc import Iterator
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4, uuid5

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from edu_doc_agent.api import router
from edu_doc_agent.api.dependencies import (
    get_arq_pool,
    get_document_dao,
    get_message_dao,
    get_session_run_dao,
)
from edu_doc_agent.config import MAX_RUN_STALE_SECONDS, Settings
from edu_doc_agent.dao import (
    Document,
    DocumentDAO,
    Message,
    MessageDAO,
    Run,
    Session,
    SessionRunDAO,
)
from edu_doc_agent.main import app
from edu_doc_agent.worker.outcomes import OutputFileSpec
from edu_doc_agent.worker.reconciler import RunReconciler
from tests.integration.dao.support import ACTIVE_STATUSES, TERMINAL_STATUSES, Database
from tests.integration.worker_fakes import install_session_logic

pytestmark = pytest.mark.integration
ALL_STATUSES = (*ACTIVE_STATUSES, *TERMINAL_STATUSES)
_PROCESS_PAYLOAD = {"message": "Проверь документы"}


@pytest.mark.parametrize("winner", ["completion", "cancellation", "concurrent"])
def test_cancel_and_publication_have_one_winner(
    runs_api, run_dao, run_sessions, winner: str
) -> None:
    async def scenario() -> None:
        previous = await run_dao.create_queued_run("race", input_message="Предыдущий запрос")
        assert await run_dao.claim_run_for_execution(previous.id) == 0
        assert await run_dao.mark_run_completed(
            previous.id,
            reply="Предыдущий ответ",
            files=[
                OutputFileSpec(
                    "previous.docx", "application/octet-stream", 1, "old", "check_protocol"
                )
            ],
        )
        source = await DocumentDAO(run_sessions).create_document(
            session_id="race",
            doc_id=uuid4(),
            filename="source.docx",
            content_type="application/octet-stream",
            size_bytes=1,
            storage_key="input",
        )
        run = await run_dao.create_queued_run("race", input_message="Синтетический запрос")
        assert await run_dao.claim_run_for_execution(run.id) == 0
        files = [
            OutputFileSpec("test.docx", "application/octet-stream", 1, "test", "check_protocol")
        ]

        async def publish():
            return await run_dao.mark_run_completed(run.id, reply="Готово", files=files)

        session_url = f"/api/v1/sessions/{run.session_id}"
        run_url = f"{session_url}/runs/{run.id}"
        async with runs_api as client:
            if winner == "concurrent":
                finished, response = await asyncio.gather(
                    publish(), client.post(f"{run_url}/cancel")
                )
                assert response.status_code == 200
                assert response.json()["status"] == ("completed" if finished else "running")
            elif winner == "completion":
                assert await publish()
                response = await client.post(f"{run_url}/cancel")
            else:
                response = await client.post(f"{run_url}/cancel")
                assert response.json()["status"] == "running"

            if response.json()["status"] == "completed":
                assert response.json()["cancel_requested_at"] is None
                assert response.json()["reply"] == "Готово"
                assert len(response.json()["files"]) == 1
            else:
                requested = response.json()["cancel_requested_at"]
                assert response.status_code == 200 and requested
                assert response.json()["status"] == "running"
                assert (await client.post(f"{run_url}/cancel")).json()[
                    "cancel_requested_at"
                ] == requested
                assert (await client.get(run_url)).json()["cancel_requested_at"] == requested
                snapshot = (await client.get(session_url)).json()
                assert snapshot["active_run"]["cancel_requested_at"] == requested
                assert (
                    await client.post(f"{session_url}/process", json=_PROCESS_PAYLOAD)
                ).status_code == 409
                assert not await publish()
                assert not await run_dao.mark_run_waiting_for_input(
                    run.id, pending_question={"question": "Поздний вопрос"}, files=files
                )
                assert await run_dao.finish_requested_cancellation(run.id, 0, 0)
                after = (await client.get(run_url)).json()
                assert after["status"] == "cancelled"
                assert after["cancel_requested_at"] == requested
                assert after["reply"] is None and after["question"] is None and after["files"] == []
                history = (await client.get(session_url)).json()
                assert {item["filename"] for item in history["documents"]} == {
                    source.filename,
                    "previous.docx",
                }
                assert any(
                    message["content"] == "Предыдущий ответ" for message in history["messages"]
                )
                async with run_sessions() as db:
                    messages = (
                        await db.scalars(select(Message).where(Message.run_id == run.id))
                    ).all()
                    assert [(message.role, message.content) for message in messages] == [
                        ("user", "Синтетический запрос")
                    ]

    asyncio.run(scenario())


def test_reconciler_finalizes_cancellation_after_worker_disappears(
    run_sessions, run_dao, redis_pool
) -> None:
    async def scenario() -> None:
        run = await run_dao.create_queued_run("crashed")
        assert await run_dao.claim_run_for_execution(run.id) == 0
        await run_dao.cancel_run(run.session_id, run.id)
        # Завершение отмены зависит от PostgreSQL даже при недоступной очереди.
        redis_pool.ping = AsyncMock(side_effect=RedisConnectionError("synthetic disconnect"))
        reconciler = RunReconciler(dao=run_dao, redis=redis_pool)
        assert (await reconciler.reconcile()).cancelled_count == 0
        async with run_sessions() as db:
            await db.execute(
                update(Run)
                .where(Run.id == run.id)
                .values(last_heartbeat_at=func.clock_timestamp() - timedelta(minutes=5))
            )
            await db.commit()
        assert (await reconciler.reconcile()).cancelled_count == 1
        assert not await run_dao.touch_heartbeat(run.id)
        assert not await run_dao.mark_run_completed(run.id, reply="Устаревший ответ")
        assert not await run_dao.requeue_running_run(run.id)
        assert (await run_dao.get_run(run.session_id, run.id)).status == "cancelled"
        assert (await run_dao.create_queued_run(run.session_id)).id != run.id

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"action": "check"},
        {"message": ""},
        {"message": " \t\n"},
        {"message": "a\x00b"},
        {"message": "Проверить", "action": "resume"},
    ],
)
def test_invalid_process_has_no_persistent_or_queue_effects(
    runs_api, run_sessions, redis_pool, payload
) -> None:
    async def scenario() -> None:
        async with runs_api as client:
            response = await client.post("/api/v1/sessions/invalid/process", json=payload)
        assert response.status_code == 422
        assert await counts(run_sessions) == (0, 0)
        async with run_sessions() as db:
            assert await db.scalar(select(func.count()).select_from(Message)) == 0
        redis_pool.enqueue_job.assert_not_awaited()

    asyncio.run(scenario())


def test_process_transaction_failure_rolls_back_initial_message(
    runs_api, run_sessions, redis_pool, monkeypatch
) -> None:
    flushed = []

    class FailAfterMessageFlush(AsyncSession):
        async def commit(self):
            await self.flush()
            # Все три INSERT выполнены в PostgreSQL, но ещё не зафиксированы.
            assert await self.scalar(select(func.count()).select_from(Message)) == 1
            assert await self.scalar(select(func.count()).select_from(Run)) == 1
            flushed.append(True)
            raise RuntimeError("synthetic failure before COMMIT")

    failing_sessions = async_sessionmaker(
        run_sessions.kw["bind"], class_=FailAfterMessageFlush, expire_on_commit=False
    )
    monkeypatch.setitem(
        app.dependency_overrides, get_session_run_dao, lambda: SessionRunDAO(failing_sessions)
    )

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="synthetic failure before COMMIT"):
            async with runs_api as client:
                await client.post("/api/v1/sessions/rollback/process", json=_PROCESS_PAYLOAD)
        assert flushed == [True]
        assert await counts(run_sessions) == (0, 0)
        async with run_sessions() as db:
            assert await db.scalar(select(func.count()).select_from(Message)) == 0
        redis_pool.enqueue_job.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("status", ALL_STATUSES)
def test_get_run_returns_concrete_status_scoped_results(
    runs_api, run_dao, run_sessions, redis_pool, status
) -> None:
    question = {
        "type": "confirmation",
        "question": "Применить исправление?",
        "options": ["Применить", "Отклонить"],
        "change_id": "synthetic-change-1",
    }
    safe_error = "Не удалось обработать документы. Повторите попытку позже."

    async def scenario() -> None:
        previous = await seed_run(run_sessions, run_dao, "completed", "results")
        foreign = await seed_run(run_sessions, run_dao, "completed", "foreign")
        run = await seed_run(run_sessions, run_dao, status, "results")
        if status == "completed":
            async with run_sessions() as db:
                await db.execute(update(Run).where(Run.id == run.id).values(resume_seq=1))
                await db.commit()
        output_id = uuid4()
        async with run_sessions() as db:
            await db.execute(
                update(Run)
                .where(Run.id == run.id)
                .values(pending_question=question, error_message=safe_error)
            )
            db.add_all(
                [
                    Message(
                        session_id="results",
                        run_id=run.id,
                        role="assistant",
                        sequence=0,
                        content="Предварительный ответ",
                    ),
                    Message(
                        session_id="results",
                        run_id=run.id,
                        role="assistant",
                        sequence=1,
                        content="Проверка завершена: найдено два замечания.",
                    ),
                    Message(
                        session_id="results",
                        run_id=previous.id,
                        role="assistant",
                        sequence=0,
                        content="Ответ другого запуска",
                    ),
                    Message(
                        session_id="foreign",
                        run_id=foreign.id,
                        role="assistant",
                        sequence=0,
                        content="Ответ другой сессии",
                    ),
                ]
            )
            for doc_id, session_id, run_id, kind, pending in [
                (output_id, "results", run.id, "check_protocol", False),
                (uuid4(), "results", run.id, "corrected_document", True),
                # Тот же run: исключение входного файла проверяет именно фильтр kind.
                (uuid4(), "results", run.id, "input", False),
                (uuid4(), "results", previous.id, "check_protocol", False),
                (uuid4(), "foreign", foreign.id, "check_protocol", False),
            ]:
                db.add(
                    Document(
                        id=doc_id,
                        session_id=session_id,
                        run_id=run_id,
                        kind=kind,
                        deletion_pending=pending,
                        filename="protocol.md",
                        content_type="text/markdown",
                        size_bytes=12,
                        storage_key=f"synthetic/{doc_id}",
                    )
                )
            await db.commit()
            stored_output = await db.get(Document, output_id)
            output_created_at = stored_output.created_at
        async with runs_api as client:
            response = await client.get(f"/api/v1/sessions/results/runs/{run.id}")
        assert response.status_code == 200, response.text
        body = response.json()
        if status == "waiting_for_input":
            assert body["question"] == {
                **question,
                "question_id": str(uuid5(run.id, str(run.resume_seq))),
            }
        else:
            assert body["question"] is None
        assert body["reply"] == (
            "Проверка завершена: найдено два замечания." if status == "completed" else None
        )
        assert body["error_message"] == (safe_error if status == "failed" else None)
        assert len(body["files"]) == 1
        item = body["files"][0]
        assert datetime.fromisoformat(item.pop("created_at")) == output_created_at
        assert item == {
            "id": str(output_id),
            "session_id": "results",
            "run_id": str(run.id),
            "kind": "check_protocol",
            "filename": "protocol.md",
            "content_type": "text/markdown",
            "size_bytes": 12,
            "doc_type": None,
            "derived_from": None,
        }
        assert not redis_pool.mock_calls

    asyncio.run(scenario())


@pytest.mark.parametrize("terminal_status", ["failed", "cancelled"])
def test_get_keeps_existing_artifacts_after_failure_or_cancellation(
    runs_api, run_dao, run_sessions, redis_pool, terminal_status
) -> None:
    async def scenario() -> None:
        run = await seed_run(run_sessions, run_dao, "waiting_for_input", "retained-artifact")
        output_id = uuid4()
        safe_error = "Не удалось обработать документы. Повторите попытку позже."
        async with run_sessions() as db:
            document = Document(
                id=output_id,
                session_id=run.session_id,
                run_id=run.id,
                kind="check_protocol",
                filename="retained-protocol.md",
                content_type="text/markdown",
                size_bytes=32,
                storage_key=f"synthetic/{output_id}",
            )
            db.add(document)
            await db.commit()
            created_at = document.created_at
        url = f"/api/v1/sessions/{run.session_id}/runs/{run.id}"
        async with runs_api as client:
            before = await client.get(url)
            assert before.status_code == 200
            assert before.json()["status"] == "waiting_for_input"
            async with run_sessions() as db:
                await db.execute(
                    update(Run)
                    .where(Run.id == run.id)
                    .values(status=terminal_status, error_message=safe_error)
                )
                await db.commit()
            after = await client.get(url)
        assert after.status_code == 200
        body = after.json()
        assert body["status"] == terminal_status
        assert body["question"] is None and body["reply"] is None
        assert body["error_message"] == (safe_error if terminal_status == "failed" else None)
        assert body["files"] == before.json()["files"]
        assert len(body["files"]) == 1
        item = body["files"][0]
        assert datetime.fromisoformat(item.pop("created_at")) == created_at
        assert item == {
            "id": str(output_id),
            "session_id": "retained-artifact",
            "run_id": str(run.id),
            "kind": "check_protocol",
            "filename": "retained-protocol.md",
            "content_type": "text/markdown",
            "size_bytes": 32,
            "doc_type": None,
            "derived_from": None,
        }
        assert not redis_pool.mock_calls

    asyncio.run(scenario())


@pytest.fixture
def run_sessions(migrated_database: Database) -> Iterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(migrated_database.url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        asyncio.run(engine.dispose())


@pytest.fixture
def run_dao(run_sessions: async_sessionmaker[AsyncSession]) -> SessionRunDAO:
    return SessionRunDAO(run_sessions)


@pytest.fixture
def runs_api(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> httpx.AsyncClient:
    message_dao = MessageDAO(run_sessions)
    document_dao = DocumentDAO(run_sessions)
    monkeypatch.setitem(app.dependency_overrides, get_message_dao, lambda: message_dao)
    monkeypatch.setitem(app.dependency_overrides, get_document_dao, lambda: document_dao)
    monkeypatch.setitem(app.dependency_overrides, get_session_run_dao, lambda: run_dao)
    app.state.redis_pool = redis_pool
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app, raise_app_exceptions=getattr(request, "param", True)
        ),
        base_url="http://test",
    )


async def seed_run(
    sessions: async_sessionmaker[AsyncSession],
    dao: SessionRunDAO,
    status: str = "queued",
    session_id: str = "synthetic-session",
) -> Run:
    run = await dao.create_queued_run(session_id)
    if status != "queued":
        async with sessions() as db:
            await db.execute(update(Run).where(Run.id == run.id).values(status=status))
            await db.commit()
    return await read_run(sessions, run.id)


async def read_run(sessions: async_sessionmaker[AsyncSession], run_id: UUID) -> Run:
    async with sessions() as db:
        run = await db.get(Run, run_id)
        assert run is not None
        return run


async def counts(sessions: async_sessionmaker[AsyncSession]) -> tuple[int, int]:
    async with sessions() as db:
        return (
            await db.scalar(select(func.count()).select_from(Session)),
            await db.scalar(select(func.count()).select_from(Run)),
        )


@pytest.mark.parametrize("status", ["queued", "running"])
def test_maintenance_preserves_status_updated_at_through_http(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    status: str,
) -> None:
    async def scenario() -> None:
        run = await seed_run(run_sessions, run_dao, status)
        async with run_sessions() as db:
            await db.execute(
                update(Run)
                .where(Run.id == run.id)
                .values(updated_at=func.clock_timestamp() - timedelta(minutes=5))
            )
            await db.commit()
        url = f"/api/v1/sessions/{run.session_id}/runs/{run.id}"
        async with runs_api as client:
            before = (await client.get(url)).json()
            if status == "running":
                assert await run_dao.touch_heartbeat(run.id, expected_reconcile_attempts=0)
                stored = await read_run(run_sessions, run.id)
                assert stored.last_heartbeat_at > run.updated_at
            else:
                assert await run_dao.mark_queued_run_checked(run.id, expected_reconcile_attempts=0)
                assert (await client.get(url)).json() == before
                assert await run_dao.list_stale_queued_runs(stale_queued_seconds=120) == []
                assert await run_dao.bump_stale_queued_run(run.id, expected_reconcile_attempts=0)
                assert await run_dao.confirm_reconcile_enqueue(
                    run.id, expected_reconcile_attempts=1
                )
                stored = await read_run(run_sessions, run.id)
                assert stored.last_queue_check_at is not None
            assert (await client.get(url)).json() == before

    asyncio.run(scenario())


def test_late_http_compensation_preserves_a_delivered_recovery(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    redis_pool: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        compensation_started, compensation_release = asyncio.Event(), asyncio.Event()
        compensate = run_dao.mark_failed_if_queued

        async def delayed_compensation(run_id, *args, **kwargs):
            compensation_started.set()
            await compensation_release.wait()
            return await compensate(run_id, *args, **kwargs)

        monkeypatch.setattr(run_dao, "mark_failed_if_queued", delayed_compensation)
        redis_pool.enqueue_job.side_effect = RedisConnectionError("synthetic outage")
        async with runs_api as client:
            request = asyncio.create_task(
                client.post("/api/v1/sessions/late-compensation/process", json=_PROCESS_PAYLOAD)
            )
            try:
                await compensation_started.wait()
                run_id = UUID(redis_pool.enqueue_job.await_args.kwargs["run_id"])
                assert await run_dao.bump_stale_queued_run(run_id, expected_reconcile_attempts=0)
                assert await run_dao.confirm_reconcile_enqueue(
                    run_id, expected_reconcile_attempts=1
                )
            finally:
                compensation_release.set()
            assert (await request).status_code == 503
            stored = await run_dao.get_run("late-compensation", run_id)
            assert (stored.status, stored.reconcile_attempts, stored.reconcile_pending) == (
                "queued",
                1,
                False,
            )
            assert await run_dao.claim_run_for_execution(run_id, expected_reconcile_attempts=1) == 1
            assert await run_dao.mark_run_completed(run_id, expected_reconcile_attempts=1)
            assert (await client.get(f"/api/v1/sessions/late-compensation/runs/{run_id}")).json()[
                "status"
            ] == "completed"

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_completed_run_is_visible_before_heartbeat_cleanup_and_cannot_be_recovered(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("edu_doc_agent.worker.runner")

    async def scenario() -> None:
        run = await run_dao.create_queued_run("completed-before-cleanup")
        started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        effects = []
        runner = module.SessionRunner(run_dao, heartbeat_interval=0.01, lease_timeout=0.6)

        async def heartbeat(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await module._finish_status_update(release.wait())

        async def logic(session_id):
            await started.wait()
            effects.append(session_id)

        monkeypatch.setattr(runner, "_heartbeat_loop", heartbeat)
        task = asyncio.create_task(runner.execute(run.session_id, run.id, logic))
        try:
            await cleaning.wait()
            async with runs_api as client:
                url = f"/api/v1/sessions/{run.session_id}/runs/{run.id}"
                response = await client.get(url)
                assert response.status_code == 200 and response.json()["status"] == "completed"
                await asyncio.sleep(0.65)
                assert not task.done()
                assert (
                    await run_dao.requeue_stale_running_runs(
                        stale_running_seconds=0, max_reconcile_attempts=3
                    )
                    == []
                )
        finally:
            release.set()
            result = await task
        assert result["status"] == "completed"
        assert (await runner.execute(run.session_id, run.id, logic))["status"] == "skipped"
        assert effects == [run.session_id]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_lease_timer_cancels_business_while_sqlalchemy_cleanup_is_pending(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = importlib.import_module("edu_doc_agent.worker.runner")

    async def scenario() -> None:
        run = await seed_run(run_sessions, run_dao)
        cleanup_started, cleanup_release, stopped = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        effects = []

        async def slow_heartbeat(*args, **kwargs):
            async with run_sessions() as db:
                try:
                    await db.execute(text("SELECT pg_sleep(10)"))
                    return False
                finally:
                    cleanup_started.set()
                    await runner._finish_status_update(cleanup_release.wait())

        monkeypatch.setattr(run_dao, "touch_heartbeat", slow_heartbeat)

        async def logic(session_id):
            try:
                await asyncio.sleep(0.18)
                effects.append("business effect after lease expiry")
            finally:
                stopped.set()

        task = asyncio.create_task(
            runner.SessionRunner(run_dao, heartbeat_interval=0.01, lease_timeout=0.08).execute(
                run.session_id, run.id, logic
            )
        )
        try:
            await cleanup_started.wait()
            await asyncio.sleep(0.20)
            assert stopped.is_set() and effects == []
            assert not task.done()
        finally:
            cleanup_release.set()
            result = await task
        assert result["status"] == "conflict"

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize("extra_days", [-1, 1])
def test_reconcile_maximum_stale_threshold_is_safe_in_postgres(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    extra_days: int,
) -> None:
    settings = Settings(
        _env_file=None,
        run_stale_running_seconds=MAX_RUN_STALE_SECONDS,
        run_stale_queued_seconds=MAX_RUN_STALE_SECONDS,
    )

    async def scenario() -> None:
        recoverable = await seed_run(run_sessions, run_dao, "running", "recoverable")
        exhausted = await seed_run(run_sessions, run_dao, "running", "exhausted")
        queued = await seed_run(run_sessions, run_dao, "queued", "queued")
        age = timedelta(seconds=MAX_RUN_STALE_SECONDS, days=extra_days)
        async with run_sessions() as db:
            await db.execute(
                update(Run)
                .where(Run.id.in_([recoverable.id, exhausted.id, queued.id]))
                .values(
                    updated_at=func.clock_timestamp() - age,
                    last_heartbeat_at=func.clock_timestamp() - age,
                )
            )
            await db.execute(
                update(Run)
                .where(Run.id == exhausted.id)
                .values(reconcile_attempts=settings.run_max_reconcile_attempts)
            )
            await db.commit()

        queued_runs = await run_dao.list_stale_queued_runs(
            stale_queued_seconds=settings.run_stale_queued_seconds,
        )
        failed_ids = await run_dao.fail_exhausted_stale_running_runs(
            stale_running_seconds=settings.run_stale_running_seconds,
            max_reconcile_attempts=settings.run_max_reconcile_attempts,
        )
        recovered_runs = await run_dao.requeue_stale_running_runs(
            stale_running_seconds=settings.run_stale_running_seconds,
            max_reconcile_attempts=settings.run_max_reconcile_attempts,
        )
        assert [run.run_id for run in queued_runs] == ([queued.id] if extra_days > 0 else [])
        assert failed_ids == ([exhausted.id] if extra_days > 0 else [])
        assert [run.run_id for run in recovered_runs] == (
            [recoverable.id] if extra_days > 0 else []
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("action", [None, "check", "generate", "qa"])
def test_post_commits_session_and_run_before_enqueue(
    runs_api: httpx.AsyncClient,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    action: str | None,
) -> None:
    async def enqueue(function: str, **kwargs):
        assert function == "process_session_task"
        assert kwargs["_job_id"] == kwargs["run_id"]
        async with run_sessions() as db:
            session = await db.get(Session, kwargs["session_id"])
            run = await db.get(Run, UUID(kwargs["run_id"]))
            assert session is not None and session.status == "active"
            assert run is not None and run.session_id == session.id and run.status == "queued"
            assert (run.input_message, run.action) == ("Проверь документы", action)
            messages = (await db.scalars(select(Message))).all()
            assert [(m.session_id, m.run_id, m.role, m.sequence, m.content) for m in messages] == [
                (session.id, run.id, "user", 0, "Проверь документы")
            ]
        return object()

    redis_pool.enqueue_job.side_effect = enqueue

    async def scenario() -> None:
        async with runs_api as client:
            response = await client.post(
                "/api/v1/sessions/synthetic-session/process",
                json={"message": "  Проверь документы\n", "action": action},
            )
        assert response.status_code == 202
        body = response.json()
        assert set(body) == {"run_id", "session_id", "status"}
        assert body["status"] == "queued" and body["session_id"] == "synthetic-session"
        run = await read_run(run_sessions, UUID(body["run_id"]))
        assert run.status == "queued"
        assert await counts(run_sessions) == (1, 1)
        redis_pool.enqueue_job.assert_awaited_once()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_concurrent_posts_create_one_session_one_active_run_and_one_job(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        original = run_dao.create_queued_run
        arrived = 0
        both_requests = asyncio.Event()

        async def start_together(*args, **kwargs):
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                both_requests.set()
            await both_requests.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(run_dao, "create_queued_run", start_together)
        async with runs_api as client:
            responses = await asyncio.gather(
                client.post("/api/v1/sessions/new-session/process", json=_PROCESS_PAYLOAD),
                client.post("/api/v1/sessions/new-session/process", json=_PROCESS_PAYLOAD),
            )
        assert sorted(response.status_code for response in responses) == [202, 409]
        assert await counts(run_sessions) == (1, 1)
        accepted = next(response.json() for response in responses if response.status_code == 202)
        run = await read_run(run_sessions, UUID(accepted["run_id"]))
        assert run.status == "queued" and run.session_id == "new-session"
        redis_pool.enqueue_job.assert_awaited_once_with(
            "process_session_task",
            session_id=run.session_id,
            run_id=str(run.id),
            _job_id=str(run.id),
        )

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("status", ALL_STATUSES)
def test_post_respects_active_and_terminal_runs(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    status: str,
) -> None:
    async def scenario() -> None:
        previous = await seed_run(run_sessions, run_dao, status)
        async with runs_api as client:
            response = await client.post(
                f"/api/v1/sessions/{previous.session_id}/process", json=_PROCESS_PAYLOAD
            )
        unchanged = await read_run(run_sessions, previous.id)
        assert (unchanged.status, unchanged.updated_at) == (status, previous.updated_at)
        if status in ACTIVE_STATUSES:
            assert response.status_code == 409
            assert await counts(run_sessions) == (1, 1)
            redis_pool.enqueue_job.assert_not_awaited()
        else:
            assert response.status_code == 202
            assert UUID(response.json()["run_id"]) != previous.id
            assert await counts(run_sessions) == (1, 2)
            redis_pool.enqueue_job.assert_awaited_once()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("runs_api", [False], indirect=True)
def test_unrelated_integrity_error_is_not_a_409(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        previous = await seed_run(run_sessions, run_dao, "completed")
        monkeypatch.setattr(router, "uuid4", lambda: previous.id)
        async with runs_api as client:
            response = await client.post(
                "/api/v1/sessions/another-session/process", json=_PROCESS_PAYLOAD
            )
        assert response.status_code == 500
        assert await counts(run_sessions) == (1, 1)  # Upsert Session тоже откатился.
        assert (await read_run(run_sessions, previous.id)).status == "completed"
        redis_pool.enqueue_job.assert_not_awaited()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize(
    ("failure", "expected_http"),
    [("timeout", 503), ("redis", 503), ("none", 503), ("internal", 500), ("deadline", 503)],
)
def test_enqueue_failure_is_compensated_and_allows_a_new_run(
    runs_api: httpx.AsyncClient,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected_http: int,
) -> None:
    async def scenario() -> None:
        run_ids = []

        async def enqueue(*args, **kwargs):
            run_ids.append(UUID(kwargs["run_id"]))
            assert (await read_run(run_sessions, run_ids[-1])).status == "queued"
            if failure == "deadline":
                await asyncio.Event().wait()
            errors = {
                "timeout": TimeoutError("synthetic-private-provider-reply"),
                "redis": RedisConnectionError("synthetic-private-provider-reply"),
                "internal": RuntimeError("synthetic-private-provider-reply"),
            }
            if failure in errors:
                raise errors[failure]
            return None

        if failure == "deadline":
            monkeypatch.setattr(router, "ENQUEUE_DEADLINE_SECONDS", 0.05)
        redis_pool.enqueue_job.side_effect = enqueue
        async with runs_api as client:
            response = await client.post(
                "/api/v1/sessions/failed-enqueue/process", json=_PROCESS_PAYLOAD
            )
            assert response.status_code == expected_http
            redis_pool.enqueue_job.assert_awaited_once()
            run = await read_run(run_sessions, run_ids[0])
            assert run.status == "failed" and run.updated_at >= run.created_at
            redis_calls = list(redis_pool.mock_calls)
            status_response = await client.get(f"/api/v1/sessions/failed-enqueue/runs/{run.id}")
            assert status_response.status_code == 200
            assert status_response.json()["error_message"] == (
                "Не удалось поставить задачу в очередь. Повторите попытку позже."
            )
            assert "synthetic-private-provider-reply" not in status_response.text
            assert redis_pool.mock_calls == redis_calls
            redis_pool.enqueue_job.side_effect = None
            retry = await client.post(
                "/api/v1/sessions/failed-enqueue/process", json=_PROCESS_PAYLOAD
            )
        assert retry.status_code == 202
        assert UUID(retry.json()["run_id"]) != run.id
        assert await counts(run_sessions) == (1, 2)

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("winner", ["compensation", "running", "completed"])
def test_compensation_and_worker_preserve_the_winning_transition(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    winner: str,
) -> None:
    runner_class = importlib.import_module("edu_doc_agent.worker.runner").SessionRunner

    async def scenario() -> None:
        started, release = asyncio.Event(), asyncio.Event()
        worker = None
        run_id = None

        async def business(session_id: str) -> None:
            started.set()
            await release.wait()

        logic = AsyncMock(side_effect=business)

        async def lost_ack(*args, **kwargs):
            nonlocal worker, run_id
            run_id = UUID(kwargs["run_id"])
            if winner != "compensation":
                worker = asyncio.create_task(
                    runner_class(run_dao).execute(kwargs["session_id"], run_id, logic)
                )
                await started.wait()
                if winner == "completed":
                    release.set()
                    await worker
            return None

        redis_pool.enqueue_job.side_effect = lost_ack
        try:
            async with runs_api as client:
                response = await client.post(
                    "/api/v1/sessions/race-session/process", json=_PROCESS_PAYLOAD
                )
            assert response.status_code == 503
            assert run_id is not None
            expected_status = "failed" if winner == "compensation" else winner
            assert (await read_run(run_sessions, run_id)).status == expected_status
            redis_pool.enqueue_job.assert_awaited_once()
            if winner == "compensation":
                result = await runner_class(run_dao).execute("race-session", run_id, logic)
                assert result["status"] == "skipped"
                logic.assert_not_awaited()
            else:
                release.set()
                assert (await worker)["status"] == "completed"
                assert (await read_run(run_sessions, run_id)).status == "completed"
                logic.assert_awaited_once_with("race-session")
        finally:
            release.set()
            if worker is not None:
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_two_executions_of_one_run_call_business_once(
    run_dao: SessionRunDAO, run_sessions: async_sessionmaker[AsyncSession]
) -> None:
    runner_class = importlib.import_module("edu_doc_agent.worker.runner").SessionRunner

    async def scenario() -> None:
        run = await seed_run(run_sessions, run_dao)
        release = asyncio.Event()

        async def business(session_id: str) -> None:
            await release.wait()

        logic = AsyncMock(side_effect=business)
        runner = runner_class(run_dao)
        tasks = [
            asyncio.create_task(runner.execute(run.session_id, run.id, logic)) for _ in range(2)
        ]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == len(pending) == 1
            assert next(iter(done)).result()["status"] == "skipped"
            assert (await read_run(run_sessions, run.id)).status == "running"
        finally:
            release.set()
            results = await asyncio.gather(*tasks)
        assert sorted(result["status"] for result in results) == ["completed", "skipped"]
        logic.assert_awaited_once_with(run.session_id)
        assert (await read_run(run_sessions, run.id)).status == "completed"

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_parallel_runs_release_db_connection_and_isolate_failure(
    migrated_database: Database,
) -> None:
    runner_class = importlib.import_module("edu_doc_agent.worker.runner").SessionRunner

    async def scenario() -> None:
        engine = create_async_engine(
            migrated_database.url, pool_size=1, max_overflow=0, pool_timeout=1
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        dao = SessionRunDAO(sessions)
        started = {key: asyncio.Event() for key in ("first", "second")}
        release = {key: asyncio.Event() for key in started}
        error = RuntimeError("synthetic first-run failure")
        tasks = []

        async def business(session_id: str) -> None:
            started[session_id].set()
            await release[session_id].wait()
            if session_id == "first":
                raise error

        try:
            runs = {key: await seed_run(sessions, dao, session_id=key) for key in started}
            tasks = [
                asyncio.create_task(runner_class(dao).execute(key, run.id, business))
                for key, run in runs.items()
            ]
            await asyncio.gather(*(event.wait() for event in started.values()))
            # Единственное соединение доступно, пока обе бизнес-функции приостановлены.
            for run in runs.values():
                assert (await read_run(sessions, run.id)).status == "running"
            release["first"].set()
            with pytest.raises(RuntimeError) as caught:
                await tasks[0]
            assert caught.value is error
            # Независимое чтение после исключения доказывает commit failed до его выхода.
            assert (await read_run(sessions, runs["first"].id)).status == "failed"
            assert (await read_run(sessions, runs["second"].id)).status == "running"
            release["second"].set()
            assert (await tasks[1])["status"] == "completed"
            assert (await read_run(sessions, runs["second"].id)).status == "completed"
        finally:
            for event in release.values():
                event.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await engine.dispose()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("status", [*ALL_STATUSES[1:], "missing"])
def test_nonqueued_or_missing_run_skips_business(
    run_dao: SessionRunDAO, run_sessions: async_sessionmaker[AsyncSession], status: str
) -> None:
    runner_class = importlib.import_module("edu_doc_agent.worker.runner").SessionRunner

    async def scenario() -> None:
        run = None if status == "missing" else await seed_run(run_sessions, run_dao, status)
        run_id = uuid4() if run is None else run.id
        logic = AsyncMock()
        result = await runner_class(run_dao).execute("synthetic-session", run_id, logic)
        assert result == {
            "status": "skipped",
            "session_id": "synthetic-session",
            "run_id": str(run_id),
        }
        logic.assert_not_awaited()
        if run is not None:
            unchanged = await read_run(run_sessions, run.id)
            assert (unchanged.status, unchanged.updated_at) == (status, run.updated_at)

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("status", ALL_STATUSES)
def test_get_returns_database_status_identifiers_and_timestamps_without_redis(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    def forbidden_redis_dependency():
        pytest.fail("GET статуса не должен получать Redis dependency")

    monkeypatch.setitem(app.dependency_overrides, get_arq_pool, forbidden_redis_dependency)

    async def scenario() -> None:
        run = await seed_run(run_sessions, run_dao, status)
        async with runs_api as client:
            response = await client.get(f"/api/v1/sessions/{run.session_id}/runs/{run.id}")
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {
            "run_id",
            "session_id",
            "status",
            "created_at",
            "updated_at",
            "question",
            "reply",
            "files",
            "error_message",
            "cancel_requested_at",
        }
        assert (UUID(body["run_id"]), body["session_id"], body["status"]) == (
            run.id,
            run.session_id,
            status,
        )
        assert datetime.fromisoformat(body["created_at"]) == run.created_at
        assert datetime.fromisoformat(body["updated_at"]) == run.updated_at
        assert not redis_pool.mock_calls

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("case", ["missing", "wrong-session"])
def test_get_returns_404_for_missing_run_or_wrong_session(
    runs_api: httpx.AsyncClient,
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    case: str,
) -> None:
    async def scenario() -> None:
        run = await seed_run(run_sessions, run_dao)
        session_id = "another-session" if case == "wrong-session" else run.session_id
        run_id = uuid4() if case == "missing" else run.id
        async with runs_api as client:
            response = await client.get(f"/api/v1/sessions/{session_id}/runs/{run_id}")
        assert response.status_code == 404
        assert (await read_run(run_sessions, run.id)).status == "queued"
        assert not redis_pool.mock_calls

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("original_status", ["running", "queued"])
@pytest.mark.parametrize("failure", ["redis", "timeout", "internal", "none"])
def test_reconcile_enqueue_failure_keeps_old_worker_fenced(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
    original_status: str,
    failure: str,
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        run = await run_dao.create_queued_run("synthetic-session")
        if original_status == "running":
            assert await run_dao.claim_run_for_execution(run.id) == 0
        async with run_sessions() as db:
            stale = func.clock_timestamp() - timedelta(minutes=5)
            await db.execute(
                update(Run)
                .where(Run.id == run.id)
                .values(updated_at=stale, last_heartbeat_at=stale)
            )
            await db.commit()

        redis_pool.ping = AsyncMock()
        redis_pool.zscore = AsyncMock(return_value=None)
        errors = {
            "redis": RedisConnectionError("synthetic outage"),
            "timeout": TimeoutError("synthetic timeout"),
            "internal": RuntimeError("synthetic enqueue failure"),
        }
        redis_pool.enqueue_job.side_effect = errors.get(failure)
        redis_pool.enqueue_job.return_value = None
        report = await reconciler_class(dao=run_dao, redis=redis_pool).reconcile()
        recovered = await read_run(run_sessions, run.id)
        assert (report.requeued_count, report.enqueued_count) == (1, 0)
        assert (recovered.status, recovered.reconcile_attempts) == ("queued", 1)
        assert recovered.reconcile_pending is True

        assert not await run_dao.mark_run_failed(run.id, expected_reconcile_attempts=0)
        assert not await run_dao.requeue_running_run(run.id, expected_reconcile_attempts=0)
        assert await run_dao.claim_run_for_execution(run.id) is None
        assert await run_dao.claim_run_for_execution(run.id, expected_reconcile_attempts=1) == 1
        assert (await read_run(run_sessions, run.id)).reconcile_pending is False
        assert not await run_dao.touch_heartbeat(run.id, expected_reconcile_attempts=0)
        assert not await run_dao.mark_run_completed(run.id, expected_reconcile_attempts=0)
        assert not await run_dao.mark_run_failed(run.id, expected_reconcile_attempts=0)
        assert await run_dao.mark_run_completed(run.id, expected_reconcile_attempts=1)

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("job_generation", [0, 1])
def test_old_arq_job_cannot_claim_a_new_generation_on_last_try(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    job_generation: int,
) -> None:
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")

    async def scenario() -> None:
        run = await run_dao.create_queued_run("synthetic-session")
        for generation in range(2):
            assert (
                await run_dao.bump_stale_queued_run(run.id, expected_reconcile_attempts=generation)
                is not None
            )
            assert await run_dao.confirm_reconcile_enqueue(
                run.id, expected_reconcile_attempts=generation + 1
            )

        logic = AsyncMock(return_value=None, side_effect=asyncio.CancelledError)
        install_session_logic(monkeypatch, tasks, logic)
        payload = {"expected_reconcile_attempts": job_generation} if job_generation else {}
        context = {
            "dao": run_dao,
            "graph": None,
            "document_dao": None,
            "message_dao": None,
            "storage": None,
            "job_try": 3,
        }
        result = await tasks.process_session_task(context, run.session_id, str(run.id), **payload)
        assert result["status"] == "skipped"
        logic.assert_not_awaited()
        unchanged = await read_run(run_sessions, run.id)
        assert (unchanged.status, unchanged.reconcile_attempts) == ("queued", 2)

        logic.side_effect = None
        context["job_try"] = 1
        result = await tasks.process_session_task(
            context,
            run.session_id,
            str(run.id),
            expected_reconcile_attempts=2,
        )
        assert result["status"] == "completed"
        assert (await read_run(run_sessions, run.id)).status == "completed"

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_cancelled_cron_preserves_pending_delivery_without_exhausting_budget(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        run = await seed_run(run_sessions, run_dao, "running")
        async with run_sessions() as db:
            await db.execute(
                update(Run)
                .where(Run.id == run.id)
                .values(last_heartbeat_at=func.clock_timestamp() - timedelta(minutes=5))
            )
            await db.commit()
        redis_pool.ping = AsyncMock()
        redis_pool.zscore = AsyncMock(return_value=None)
        redis_pool.enqueue_job.side_effect = asyncio.CancelledError
        for _ in range(3):
            with pytest.raises(asyncio.CancelledError):
                await reconciler_class(
                    dao=run_dao, redis=redis_pool, stale_queued_seconds=0
                ).reconcile()
            stored = await read_run(run_sessions, run.id)
            assert (stored.status, stored.reconcile_attempts, stored.reconcile_pending) == (
                "queued",
                1,
                True,
            )
        assert redis_pool.enqueue_job.await_count == 3
        redis_pool.enqueue_job.side_effect = None
        report = await reconciler_class(
            dao=run_dao, redis=redis_pool, stale_queued_seconds=0
        ).reconcile()
        assert report.enqueued_count == 1
        stored = await read_run(run_sessions, run.id)
        assert (stored.reconcile_attempts, stored.reconcile_pending) == (1, False)

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_pending_last_delivery_cannot_be_failed_or_replaced(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        run = await run_dao.create_queued_run("synthetic-session")
        async with run_sessions() as db:
            await db.execute(update(Run).where(Run.id == run.id).values(reconcile_attempts=2))
            await db.commit()
        pending = await run_dao.bump_stale_queued_run(run.id, expected_reconcile_attempts=2)
        assert pending is not None and pending.reconcile_pending
        assert pending.reconcile_attempts == 3
        assert not await run_dao.fail_stale_queued_run(run.id, expected_reconcile_attempts=3)
        assert await run_dao.bump_stale_queued_run(run.id, expected_reconcile_attempts=3) is None
        assert not await run_dao.confirm_reconcile_enqueue(run.id, expected_reconcile_attempts=2)
        assert await run_dao.confirm_reconcile_enqueue(run.id, expected_reconcile_attempts=3)
        assert not await run_dao.confirm_reconcile_enqueue(run.id, expected_reconcile_attempts=3)
        assert await run_dao.fail_stale_queued_run(run.id, expected_reconcile_attempts=3)

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_db_fences_worker_writes_from_previous_resume_step(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        run = await run_dao.create_queued_run("synthetic-resume", input_message="Запуск")
        question = {"type": "clarification", "question": "Какой документ проверить?"}
        assert await run_dao.claim_run_for_execution(run.id) == 0
        assert await run_dao.mark_run_waiting_for_input(run.id, pending_question=question)
        paused = await read_run(run_sessions, run.id)
        question_id = UUID(paused.pending_question["question_id"])
        assert await run_dao.resume_waiting_run(
            run.session_id, run.id, question_id=question_id, answer="План"
        )
        assert not await run_dao.mark_failed_if_queued(run.id)
        assert await run_dao.claim_run_for_execution(run.id) is None
        assert await run_dao.claim_run_for_execution(run.id, expected_resume_seq=1) == 0
        active = await read_run(run_sessions, run.id)
        assert not await run_dao.touch_heartbeat(run.id)
        assert not await run_dao.requeue_running_run(run.id)
        assert not await run_dao.mark_run_failed(run.id)
        assert not await run_dao.mark_run_waiting_for_input(run.id, pending_question=question)
        assert not await run_dao.mark_run_completed(
            run.id,
            reply="Устаревший ответ",
            files=(
                OutputFileSpec(
                    filename="stale.docx",
                    content_type="application/octet-stream",
                    size_bytes=10,
                    storage_key="synthetic/stale.docx",
                    kind="check_protocol",
                ),
            ),
        )
        stored = await read_run(run_sessions, run.id)
        assert (stored.status, stored.resume_seq, stored.pending_question) == ("running", 1, None)
        assert stored.last_heartbeat_at == active.last_heartbeat_at
        async with run_sessions() as db:
            assistant_messages = (
                await db.scalars(select(Message).where(Message.role == "assistant"))
            ).all()
            assert [(message.sequence, message.content) for message in assistant_messages] == [
                (0, question["question"])
            ]
            assert await db.scalar(select(func.count()).select_from(Document)) == 0
        assert await run_dao.mark_run_completed(run.id, expected_resume_seq=1)

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_db_queued_reconciliation_snapshot_expires_on_same_step_requeue(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        run = await run_dao.create_queued_run("synthetic-requeue")
        async with run_sessions() as db:
            await db.execute(
                update(Run)
                .where(Run.id == run.id)
                .values(updated_at=func.clock_timestamp() - timedelta(minutes=5))
            )
            await db.commit()
        [candidate] = await run_dao.list_stale_queued_runs(stale_queued_seconds=120)
        assert candidate.last_checked_at is not None
        assert await run_dao.claim_run_for_execution(run.id) == 0
        assert await run_dao.requeue_running_run(run.id)
        old = {
            "expected_reconcile_attempts": candidate.reconcile_attempts,
            "expected_resume_seq": candidate.resume_seq,
            "expected_last_checked_at": candidate.last_checked_at,
        }
        assert not await run_dao.mark_queued_run_checked(run.id, **old)
        assert not await run_dao.fail_stale_queued_run(run.id, **old)
        assert await run_dao.bump_stale_queued_run(run.id, **old) is None
        assert not await run_dao.mark_failed_if_queued(run.id)
        stored = await read_run(run_sessions, run.id)
        assert (stored.status, stored.reconcile_attempts, stored.last_queue_check_at) == (
            "queued",
            0,
            None,
        )

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_reconciler_reaches_lost_run_after_a_full_page_of_existing_jobs(
    run_dao: SessionRunDAO,
    run_sessions: async_sessionmaker[AsyncSession],
    redis_pool: AsyncMock,
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        ids = [UUID(int=i + 1) for i in range(101)]
        async with run_sessions() as db:
            db.add_all([Session(id=f"synthetic-{i}", status="active") for i in range(101)])
            await db.flush()
            db.add_all(
                [
                    Run(id=identifier, session_id=f"synthetic-{i}", status="queued")
                    for i, identifier in enumerate(ids)
                ]
            )
            await db.flush()
            await db.execute(
                update(Run).values(updated_at=func.clock_timestamp() - timedelta(minutes=5))
            )
            await db.commit()
        existing_jobs = {str(identifier) for identifier in ids[:100]}
        redis_pool.ping = AsyncMock()

        async def score(queue_name, job_id):
            return 1 if job_id in existing_jobs else None

        redis_pool.zscore = AsyncMock(side_effect=score)
        first = await reconciler_class(
            dao=run_dao, redis=redis_pool, stale_queued_seconds=0
        ).reconcile()
        assert first.enqueued_count == 0
        second = await reconciler_class(
            dao=run_dao, redis=redis_pool, stale_queued_seconds=0
        ).reconcile()
        assert second.enqueued_count == 1
        assert redis_pool.enqueue_job.call_args.kwargs["run_id"] == str(ids[100])

    asyncio.run(asyncio.wait_for(scenario(), 30))
