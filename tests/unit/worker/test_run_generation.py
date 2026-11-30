"""Поколение восстановления связывает ARQ-задачу с владельцем Run."""

import asyncio
import importlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from arq.connections import ArqRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from edu_doc_agent.dao import ReconciledRun, SessionRunDAO
from tests.fakes import InMemorySessionRunDAO


@pytest.mark.parametrize(
    "error", [RedisConnectionError("synthetic outage"), TimeoutError(), RuntimeError()]
)
def test_enqueue_failure_preserves_generations(error: Exception) -> None:
    reconciler_module = importlib.import_module("edu_doc_agent.worker.reconciler")

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        runs = [await dao.create_queued_run(f"synthetic-{i}") for i in range(2)]
        for run in runs:
            await dao.claim_run_for_execution(run.id)
            run.last_heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
        redis = redis_for_reconcile()
        redis.enqueue_job.side_effect = error

        report = await reconciler_module.RunReconciler(dao=dao, redis=redis).reconcile()

        assert report.requeued_count == 2
        assert report.enqueued_count == 0
        for run in runs:
            assert (run.status, run.reconcile_attempts, run.reconcile_pending) == (
                "queued",
                1,
                True,
            )
            assert not await dao.mark_run_failed(run.id, expected_reconcile_attempts=0)

    asyncio.run(scenario())


@pytest.mark.parametrize("resume_seq", [0, 3])
def test_reconciler_includes_generation_in_job_payload(resume_seq: int) -> None:
    reconciler_module = importlib.import_module("edu_doc_agent.worker.reconciler")

    async def scenario() -> None:
        dao = AsyncMock(spec=SessionRunDAO)
        run = ReconciledRun(uuid4(), "synthetic-session", 2, resume_seq=resume_seq)
        dao.fail_exhausted_stale_running_runs.return_value = []
        dao.requeue_stale_running_runs.return_value = [run]
        dao.list_stale_queued_runs.return_value = []
        redis = AsyncMock(spec=ArqRedis)
        redis.default_queue_name = "arq:queue"
        redis.ping = AsyncMock()

        report = await reconciler_module.RunReconciler(dao=dao, redis=redis).reconcile()

        assert report.enqueued_count == 1
        payload = redis.enqueue_job.call_args.kwargs
        assert payload["expected_reconcile_attempts"] == 2
        assert payload["resume_seq"] == resume_seq
        resume_suffix = f":resume:{resume_seq}" if resume_seq else ""
        assert payload["_job_id"] == f"{run.run_id}{resume_suffix}:reconcile:2"

    asyncio.run(scenario())


@pytest.mark.parametrize("generation", [0, 1])
def test_old_job_on_last_try_cannot_claim_recovered_run(
    monkeypatch: pytest.MonkeyPatch, generation: int
) -> None:
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("synthetic-session")
        run.reconcile_attempts = 2
        logic = AsyncMock(return_value=None, side_effect=asyncio.CancelledError)
        monkeypatch.setattr(tasks, "GraphSessionAdapter", lambda **_: logic)
        base_ctx = {
            "dao": dao,
            "graph": object(),
            "document_dao": object(),
            "message_dao": object(),
            "storage": object(),
        }
        # Старые API-задачи не имеют поколения в payload и относятся к поколению 0.
        payload = {"expected_reconcile_attempts": generation} if generation else {}
        result = await tasks.process_session_task(
            {**base_ctx, "job_try": 3}, run.session_id, str(run.id), **payload
        )
        assert result["status"] == "skipped"
        assert run.status == "queued"
        assert run.reconcile_attempts == 2
        logic.assert_not_awaited()

        # Штатный retry сохраняет поколение, а счётчик ARQ начинается заново.
        with pytest.raises(asyncio.CancelledError):
            await tasks.process_session_task(
                {**base_ctx, "job_try": 1},
                run.session_id,
                str(run.id),
                expected_reconcile_attempts=2,
            )
        assert run.status == "queued"
        logic.side_effect = None
        result = await tasks.process_session_task(
            {**base_ctx, "job_try": 2},
            run.session_id,
            str(run.id),
            expected_reconcile_attempts=2,
        )
        assert result["status"] == "completed"
        assert run.status == "completed"

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def redis_for_reconcile(queue_name: str = "arq:queue") -> AsyncMock:
    redis = AsyncMock(spec=ArqRedis)
    redis.default_queue_name = queue_name
    redis.ping = AsyncMock()
    redis.zscore = AsyncMock(return_value=None)
    redis.exists = AsyncMock(return_value=0)
    return redis


def test_queued_recovery_ignores_jobs_from_previous_steps_and_generations() -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("synthetic-session")
        run.resume_seq = 2
        run.reconcile_attempts = 1
        run.updated_at -= timedelta(minutes=5)
        redis = redis_for_reconcile()
        obsolete_ids = {
            f"{run.id}:resume:1:reconcile:1",
            f"{run.id}:resume:2",
            f"{run.id}:reconcile:1",
        }

        async def score(queue_name: str, job_id: str) -> int | None:
            return 1 if job_id in obsolete_ids else None

        redis.zscore.side_effect = score
        report = await reconciler_class(dao=dao, redis=redis).reconcile()

        assert report.enqueued_count == 1
        redis.zscore.assert_awaited_once_with("arq:queue", f"{run.id}:resume:2:reconcile:1")
        redis.enqueue_job.assert_awaited_once_with(
            "process_session_task",
            session_id=run.session_id,
            run_id=str(run.id),
            expected_reconcile_attempts=2,
            is_resume=True,
            resume_seq=2,
            _job_id=f"{run.id}:resume:2:reconcile:2",
            _queue_name="arq:queue",
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("generation", [1, 3])
def test_queued_scan_does_not_mutate_a_fresh_requeue_of_same_step(generation: int) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("synthetic-session")
        run.resume_seq = 2
        run.reconcile_attempts = generation
        run.updated_at -= timedelta(minutes=5)
        redis = redis_for_reconcile()

        async def score(queue_name: str, job_id: str) -> None:
            token = {"expected_reconcile_attempts": generation, "expected_resume_seq": 2}
            assert await dao.claim_run_for_execution(run.id, **token) == generation
            assert await dao.requeue_running_run(run.id, **token)

        redis.zscore.side_effect = score
        report = await reconciler_class(dao=dao, redis=redis).reconcile()

        assert (report.failed_count, report.requeued_count, report.enqueued_count) == (0, 0, 0)
        assert (run.status, run.reconcile_attempts, run.resume_seq) == ("queued", generation, 2)
        redis.enqueue_job.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("generation", [1, 3])
def test_saved_arq_result_confirms_pending_delivery(generation: int) -> None:
    from arq.constants import result_key_prefix

    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("synthetic-session")
        run.reconcile_attempts = generation
        run.reconcile_pending = True
        redis = redis_for_reconcile()
        redis.enqueue_job.return_value = None
        redis.exists.return_value = 1
        reconciler = reconciler_class(dao=dao, redis=redis, stale_queued_seconds=0)

        report = await reconciler.reconcile()
        assert report.enqueued_count == 1
        assert not run.reconcile_pending
        assert run.reconcile_attempts == generation
        redis.exists.assert_awaited_once_with(f"{result_key_prefix}{run.id}:reconcile:{generation}")
        redis.enqueue_job.return_value = object()
        report = await reconciler.reconcile()
        if generation == 3:
            assert report.failed_count == 1 and run.status == "failed"
        else:
            assert report.enqueued_count == 1 and run.reconcile_attempts == generation + 1

    asyncio.run(scenario())


def test_late_post_compensation_cannot_fail_a_delivered_recovery() -> None:
    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("synthetic-session")
        assert await dao.bump_stale_queued_run(run.id, expected_reconcile_attempts=0)
        assert await dao.confirm_reconcile_enqueue(run.id, expected_reconcile_attempts=1)
        assert not await dao.mark_failed_if_queued(run.id)
        assert await dao.claim_run_for_execution(run.id, expected_reconcile_attempts=1) == 1
        assert await dao.mark_run_completed(run.id, expected_reconcile_attempts=1)

    asyncio.run(scenario())


@pytest.mark.parametrize("pending", [False, True])
def test_cron_delivers_queued_candidates_before_page_scan_times_out(pending: bool) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        runs = []
        for i in range(100):
            run = await dao.create_queued_run(f"synthetic-{i}", run_id=UUID(int=i + 1))
            run.updated_at = datetime.now(UTC) - timedelta(minutes=5)
            run.reconcile_attempts = 1 if pending else 0
            run.reconcile_pending = pending
            runs.append(run)
        redis = redis_for_reconcile()
        queue = set()

        async def enqueue(*args, **kwargs):
            queue.add(kwargs["_job_id"])
            return object()

        redis.enqueue_job.side_effect = enqueue
        for _ in range(3):
            checks = 0
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(None) as cron_deadline:

                    async def score(queue_name, job_id):
                        nonlocal checks
                        checks += 1
                        if checks == 6:
                            # Медленный ZSCORE исчерпал срок cron до конца страницы.
                            # Управляем сроком явно, без зависимости от скорости CI.
                            cron_deadline.reschedule(asyncio.get_running_loop().time())
                            await asyncio.sleep(0)
                        return 1 if job_id in queue else None

                    redis.zscore.side_effect = score
                    await reconciler_class(dao=dao, redis=redis).reconcile()
            assert queue, "Cron должен доставить задачи до окончания обхода страницы"
        assert len(queue) >= 10
        assert all(run.status == "queued" and run.reconcile_attempts <= 1 for run in runs)
        assert all(not run.reconcile_pending for run in runs if f"{run.id}:reconcile:1" in queue)

    asyncio.run(scenario())


def test_repeated_cron_cancellation_before_enqueue_does_not_exhaust_budget() -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("synthetic-session")
        await dao.claim_run_for_execution(run.id)
        run.last_heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
        # Cron отменён после commit партии, до первого enqueue, три раза подряд.
        redis = redis_for_reconcile()
        redis.enqueue_job.side_effect = asyncio.CancelledError
        for _ in range(3):
            with pytest.raises(asyncio.CancelledError):
                await reconciler_class(dao=dao, redis=redis, stale_queued_seconds=0).reconcile()
            assert (run.status, run.reconcile_attempts, run.reconcile_pending) == (
                "queued",
                1,
                True,
            )
        assert redis.enqueue_job.await_count == 3

        redis.enqueue_job.side_effect = None
        report = await reconciler_class(dao=dao, redis=redis, stale_queued_seconds=0).reconcile()
        assert report.enqueued_count == 1
        assert (run.reconcile_attempts, run.reconcile_pending) == (1, False)

    asyncio.run(scenario())


def test_reserved_running_is_delivered_before_queued_page_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("synthetic-session")
        await dao.claim_run_for_execution(run.id)
        run.last_heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
        redis = redis_for_reconcile()
        # Даже если последующая выборка queued не успела завершиться,
        # зарезервированный running уже должен быть доставлен.
        monkeypatch.setattr(
            dao, "list_stale_queued_runs", AsyncMock(side_effect=asyncio.CancelledError)
        )
        with pytest.raises(asyncio.CancelledError):
            await reconciler_class(dao=dao, redis=redis).reconcile()
        redis.enqueue_job.assert_awaited_once()
        assert (run.status, run.reconcile_attempts, run.reconcile_pending) == (
            "queued",
            1,
            False,
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [RedisConnectionError(), TimeoutError(), RuntimeError(), None])
def test_unconfirmed_last_delivery_can_be_retried_without_a_new_generation(failure) -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("synthetic-session")
        run.reconcile_attempts = 2  # Две ранее подтверждённые доставки.
        redis = redis_for_reconcile()
        redis.enqueue_job.side_effect = failure
        redis.enqueue_job.return_value = None
        for _ in range(4):
            report = await reconciler_class(
                dao=dao, redis=redis, stale_queued_seconds=0
            ).reconcile()
            assert (report.failed_count, report.enqueued_count) == (0, 0)
            assert (run.status, run.reconcile_attempts, run.reconcile_pending) == (
                "queued",
                3,
                True,
            )
        assert {c.kwargs["_job_id"] for c in redis.enqueue_job.await_args_list} == {
            f"{run.id}:reconcile:3"
        }
        redis.enqueue_job.side_effect = None
        redis.enqueue_job.return_value = object()
        report = await reconciler_class(dao=dao, redis=redis, stale_queued_seconds=0).reconcile()
        assert report.enqueued_count == 1
        assert not run.reconcile_pending
        # Подтверждённая, но снова потерянная третья доставка исчерпывает лимит.
        report = await reconciler_class(dao=dao, redis=redis, stale_queued_seconds=0).reconcile()
        assert report.failed_count == 1
        assert run.status == "failed"

    asyncio.run(scenario())


def test_cancellation_after_redis_accepts_job_recovers_unprocessed_batch() -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        runs = [await dao.create_queued_run(f"synthetic-{i}") for i in range(2)]
        for run in runs:
            await dao.claim_run_for_execution(run.id)
            run.last_heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
        queue = set()
        redis = redis_for_reconcile()

        async def accepted_then_cancelled(*args, **kwargs):
            queue.add(kwargs["_job_id"])
            raise asyncio.CancelledError

        redis.enqueue_job.side_effect = accepted_then_cancelled
        with pytest.raises(asyncio.CancelledError):
            await reconciler_class(dao=dao, redis=redis).reconcile()
        assert all(r.reconcile_attempts == 1 and r.reconcile_pending for r in runs)
        redis.enqueue_job.side_effect = None

        async def score(queue_name, job_id):
            return 1 if job_id in queue else None

        redis.zscore.side_effect = score
        report = await reconciler_class(dao=dao, redis=redis, stale_queued_seconds=0).reconcile()
        assert report.enqueued_count == 1  # Первая job уже в Redis, вторая доставлена сейчас.
        assert all(r.reconcile_attempts == 1 and not r.reconcile_pending for r in runs)

    asyncio.run(scenario())


@pytest.mark.parametrize("override", [None, "synthetic:override-queue"])
def test_cron_uses_worker_pool_queue_for_lookup_and_enqueue(override: str | None) -> None:
    tasks = importlib.import_module("edu_doc_agent.worker.tasks")

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        existing = await dao.create_queued_run("existing")
        missing = await dao.create_queued_run("missing")
        redis = redis_for_reconcile("synthetic:named-queue")
        expected_queue = override or redis.default_queue_name

        async def score(queue_name, job_id):
            assert queue_name == expected_queue
            return 1 if job_id == str(existing.id) else None

        redis.zscore.side_effect = score
        report = await tasks.reconcile_stale_runs_task(
            {"dao": dao, "redis": redis, "stale_queued_seconds": 0, "queue_name": override}
        )
        assert report["enqueued_count"] == 1
        assert existing.reconcile_attempts == 0
        redis.enqueue_job.assert_awaited_once_with(
            "process_session_task",
            session_id=missing.session_id,
            run_id=str(missing.id),
            expected_reconcile_attempts=1,
            is_resume=False,
            resume_seq=0,
            _job_id=f"{missing.id}:reconcile:1",
            _queue_name=expected_queue,
        )

    asyncio.run(scenario())


def test_checked_page_does_not_starve_the_101st_lost_run() -> None:
    reconciler_class = importlib.import_module("edu_doc_agent.worker.reconciler").RunReconciler

    async def scenario() -> None:
        dao = InMemorySessionRunDAO()
        old = datetime.now(UTC) - timedelta(minutes=5)
        runs = []
        for i in range(101):
            run = await dao.create_queued_run(f"synthetic-{i}", run_id=UUID(int=i + 1))
            run.updated_at = old
            runs.append(run)
        existing_jobs = {str(r.id) for r in runs[:100]}
        redis = redis_for_reconcile()

        async def score(queue_name, job_id):
            return 1 if job_id in existing_jobs else None

        redis.zscore.side_effect = score
        first = await reconciler_class(dao=dao, redis=redis, stale_queued_seconds=0).reconcile()
        assert first.enqueued_count == 0
        assert all(r.last_queue_check_at > old and r.updated_at == old for r in runs[:100])
        # Новый экземпляр cron, без сохранённого в памяти курсора.
        second = await reconciler_class(dao=dao, redis=redis, stale_queued_seconds=0).reconcile()
        assert second.enqueued_count == 1
        assert redis.enqueue_job.call_args.kwargs["run_id"] == str(runs[100].id)
        assert runs[100].reconcile_attempts == 1

    asyncio.run(scenario())
