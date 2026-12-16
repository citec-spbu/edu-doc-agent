"""Очистка рабочих копий графа после отзыва поколения исполнителя."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from edu_doc_agent.dao import DocumentDAO, LocalFileStorage, Run, Session, SessionRunDAO
from edu_doc_agent.dao.graph_workspaces import graph_thread_id
from edu_doc_agent.orchestration.output import save_output, write_guard
from edu_doc_agent.orchestration.session import connection_pool, setup_postgres
from edu_doc_agent.worker.reconciler import DEFAULT_BATCH_LIMIT, RunReconciler
from edu_doc_agent.worker.runner import SessionRunner
from edu_doc_agent.worker.tasks import reconcile_stale_runs_task
from tests.integration.dao.support import Database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def workspace_sessions(database: Database):
    conn = database.url.set(drivername="postgresql").render_as_string(hide_password=False)
    async with connection_pool(conn) as pool:
        await setup_postgres(pool)
    engine = create_async_engine(database.url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def seed_checkpoint(sessions, thread_id):
    async with sessions.begin() as db:
        for statement in (
            "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint) "
            "VALUES (:thread, 'checkpoint', '{}')",
            "INSERT INTO checkpoint_blobs (thread_id, channel, version, type) "
            "VALUES (:thread, 'messages', '1', 'json')",
            "INSERT INTO checkpoint_writes (thread_id, checkpoint_id, task_id, idx, channel, blob) "
            "VALUES (:thread, 'checkpoint', 'task', 0, 'messages', 'test')",
        ):
            await db.execute(text(statement), {"thread": thread_id})
        for namespace in ("documents", "findings", "changes"):
            await db.execute(
                text("INSERT INTO store (prefix, key, value) VALUES (:prefix, 'item', '{}')"),
                {"prefix": f"{namespace}.{thread_id}"},
            )


async def workspace_counts(sessions, thread_id):
    async with sessions() as db:
        counts = await db.execute(
            text(
                "SELECT (SELECT count(*) FROM checkpoints WHERE thread_id=:thread), "
                "(SELECT count(*) FROM checkpoint_blobs WHERE thread_id=:thread), "
                "(SELECT count(*) FROM checkpoint_writes WHERE thread_id=:thread), "
                "(SELECT count(*) FROM store WHERE prefix = ANY(:prefixes))"
            ),
            {
                "thread": thread_id,
                "prefixes": [f"{ns}.{thread_id}" for ns in ("documents", "findings", "changes")],
            },
        )
        return counts.one()


@pytest.mark.parametrize("stale_status", ["running", "queued"])
def test_recovery_retires_only_fenced_workspaces(
    migrated_database: Database, tmp_path: Path, stale_status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = migrated_database.url
    storage = LocalFileStorage(tmp_path / "files")
    session_id = "synthetic-recovery"

    async def scenario():
        engine = create_async_engine(url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        dao = SessionRunDAO(sessions)
        documents = DocumentDAO(sessions)
        redis = AsyncMock(default_queue_name="test")
        redis.zscore.return_value = None
        reconciler = RunReconciler(
            dao=dao, redis=redis, workspace_storage=storage, max_reconcile_attempts=1
        )

        async def make_stale(generation):
            if stale_status == "queued":
                assert await dao.requeue_running_run(
                    run.id, expected_resume_seq=1, expected_reconcile_attempts=generation
                )
            async with sessions.begin() as db:
                old = func.clock_timestamp() - timedelta(minutes=5)
                await db.execute(
                    update(Run)
                    .where(Run.id == run.id)
                    .values(last_heartbeat_at=old, updated_at=old)
                )

        async def save(thread_id, name):
            return await save_output(
                storage, session_id=thread_id, doc_id=name, filename=name, content=b"synthetic"
            )

        try:
            conn = url.set(drivername="postgresql").render_as_string(hide_password=False)
            async with connection_pool(conn) as pool:
                await setup_postgres(pool)
            run = await dao.create_queued_run(session_id)
            assert await dao.claim_run_for_execution(run.id) == 0
            published = await dao.prepare_graph_step(run.id, 0, 0)
            await seed_checkpoint(sessions, published)
            assert await dao.mark_run_waiting_for_input(
                run.id, pending_question={"question": "Продолжить?"}, graph_thread_id=published
            )
            paused = await dao.get_run(session_id, run.id)
            await dao.resume_waiting_run(
                session_id,
                run.id,
                question_id=UUID(paused.pending_question["question_id"]),
                answer="Да",
            )
            assert await dao.claim_run_for_execution(run.id, expected_resume_seq=1) == 0
            abandoned = await dao.prepare_graph_step(run.id, 1, 0)
            orphan = await save(abandoned, "old.docx")
            registered = await save(abandoned, "registered.docx")
            doc = await documents.register_output_document(
                session_id=session_id,
                run_id=run.id,
                filename="registered.docx",
                storage_key=registered,
                kind="check_protocol",
                content_type="application/octet-stream",
                size_bytes=9,
            )
            # Штатный возврат в очередь продолжает ту же рабочую копию.
            assert await dao.requeue_running_run(run.id, expected_resume_seq=1)
            await reconciler.reconcile()
            assert await dao.claim_run_for_execution(run.id, expected_resume_seq=1) == 0
            assert await dao.prepare_graph_step(run.id, 1, 0) == abandoned
            assert await storage.read(orphan) == b"synthetic"
            await make_stale(0)
            if stale_status == "running":
                async with dao.guard_graph_write(run.id, 1, 0) as allowed:
                    assert allowed
                    assert (await reconciler.reconcile()).requeued_count == 0

            clear_files = storage.delete_workspace_files

            async def interrupted_cleanup(*args, **kwargs):
                await clear_files(*args, **kwargs)
                raise OSError("synthetic interruption after unlink")

            with monkeypatch.context() as patch:
                patch.setattr(storage, "delete_workspace_files", interrupted_cleanup)
                with pytest.raises(OSError, match="synthetic interruption"):
                    await reconciler.reconcile()
            assert not await storage.exists(orphan)
            assert await workspace_counts(sessions, abandoned) == (1, 1, 1, 3)

            assert (
                await dao.claim_run_for_execution(
                    run.id, expected_resume_seq=1, expected_reconcile_attempts=1
                )
                == 1
            )
            current = await dao.prepare_graph_step(run.id, 1, 1)
            assert current and current != abandoned
            token = write_guard.set(lambda: dao.guard_graph_write(run.id, 1, 0))
            try:
                with pytest.raises(asyncio.CancelledError):
                    await save(abandoned, "late.docx")
            finally:
                write_guard.reset(token)
            async with dao.guard_graph_write(run.id, 1, 1) as allowed:
                assert allowed
                await reconciler.reconcile()
                current_file = await save(current, "current.docx")
            if stale_status == "running":
                await reconciler.reconcile()
                assert await workspace_counts(sessions, abandoned) == (0, 0, 0, 0)
            assert await workspace_counts(sessions, current) == (1, 1, 1, 3)
            assert await storage.read(current_file) == b"synthetic"

            await make_stale(1)
            assert (await reconciler.reconcile()).failed_count == 1
            await reconciler.reconcile()
            failed = await dao.get_run(session_id, run.id)
            assert failed.status == "failed" and failed.graph_thread_id == published
            assert failed.active_graph_thread_id is None and failed.retired_graph_thread_ids is None
            assert await workspace_counts(sessions, abandoned) == (0, 0, 0, 0)
            assert await workspace_counts(sessions, current) == (0, 0, 0, 0)
            assert not await storage.exists(current_file)
            assert await workspace_counts(sessions, published) == (1, 1, 1, 3)
            assert (await documents.get_document(session_id, doc.id)).storage_key == registered
            assert await storage.read(registered) == b"synthetic"
        finally:
            await engine.dispose()

    asyncio.run(asyncio.wait_for(scenario(), timeout=30))


@pytest.mark.parametrize("failure", ["graph_error", "deadline", "final_attempt"])
def test_worker_failure_retires_prepared_workspace(
    migrated_database: Database, tmp_path: Path, failure: str
) -> None:
    storage = LocalFileStorage(tmp_path / "files")

    async def scenario():
        async with workspace_sessions(migrated_database) as sessions:
            dao = SessionRunDAO(sessions)
            run = await dao.create_queued_run("synthetic-worker-failure")
            thread = graph_thread_id(run.id, 0, 0)
            ready = asyncio.Event()

            async def graph_step(session_id, *, run_id, resume_seq, generation):
                assert await dao.prepare_graph_step(run_id, resume_seq, generation) == thread
                await seed_checkpoint(sessions, thread)
                await storage.save(
                    session_id=thread, doc_id="output", filename="output.docx", content=b"draft"
                )
                if failure == "graph_error":
                    raise RuntimeError("synthetic graph failure")
                ready.set()
                await asyncio.Event().wait()

            runner = SessionRunner(dao, heartbeat_interval=None, workspace_storage=storage)
            task = asyncio.create_task(
                runner.execute(
                    run.session_id,
                    run.id,
                    graph_step,
                    job_try=3 if failure == "final_attempt" else 1,
                    job_deadline=asyncio.get_running_loop().time()
                    if failure == "deadline"
                    else None,
                )
            )
            if failure == "graph_error":
                with pytest.raises(RuntimeError, match="synthetic graph failure"):
                    await task
            else:
                await ready.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

            failed = await dao.get_run(run.session_id, run.id)
            assert failed.status == "failed"
            assert failed.active_graph_thread_id is None
            assert failed.retired_graph_thread_ids == [thread]
            key = storage.key_for(thread, "output", "output.docx")
            assert await workspace_counts(sessions, thread) == (1, 1, 1, 3)
            assert await storage.read(key) == b"draft"
            await dao.cleanup_retired_graph_workspaces(storage, limit=1)
            assert (await dao.get_run(run.session_id, run.id)).retired_graph_thread_ids is None
            assert await workspace_counts(sessions, thread) == (0, 0, 0, 0)
            assert not await storage.exists(key)

    asyncio.run(asyncio.wait_for(scenario(), timeout=30))


def test_cleanup_continues_past_failed_run_and_retries_it(
    migrated_database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = LocalFileStorage(tmp_path / "files")

    async def scenario():
        async with workspace_sessions(migrated_database) as sessions:
            dao = SessionRunDAO(sessions)
            workspaces = []
            for i in (1, 2):
                run = await dao.create_queued_run(f"synthetic-cleanup-{i}", run_id=UUID(int=i))
                assert await dao.claim_run_for_execution(run.id) == 0
                thread = await dao.prepare_graph_step(run.id, 0, 0)
                await seed_checkpoint(sessions, thread)
                key = await storage.save(
                    session_id=thread, doc_id="output", filename="output.docx", content=b"draft"
                )
                workspaces.append((run, thread, key))
            retired = await dao.requeue_stale_running_runs(
                stale_running_seconds=0, max_reconcile_attempts=1
            )
            assert len(retired) == 2
            (first, first_thread, first_file), (second, second_thread, second_file) = workspaces
            delete_files = storage.delete_workspace_files

            async def fail_first(thread_id, *, keep):
                if thread_id == first_thread:
                    raise PermissionError("synthetic deletion failure")
                await delete_files(thread_id, keep=keep)

            with monkeypatch.context() as patch:
                patch.setattr(storage, "delete_workspace_files", fail_first)
                for _ in range(2):
                    with pytest.raises(PermissionError, match="synthetic deletion failure"):
                        await dao.cleanup_retired_graph_workspaces(storage, limit=2)
                    pending = await dao.get_run(first.session_id, first.id)
                    assert pending.retired_graph_thread_ids == [first_thread]
                    assert await workspace_counts(sessions, first_thread) == (1, 1, 1, 3)
                    assert await storage.read(first_file) == b"draft"
                    cleaned = await dao.get_run(second.session_id, second.id)
                    assert cleaned.retired_graph_thread_ids is None
                    assert await workspace_counts(sessions, second_thread) == (0, 0, 0, 0)
                    assert not await storage.exists(second_file)
            await dao.cleanup_retired_graph_workspaces(storage, limit=2)
            assert (await dao.get_run(first.session_id, first.id)).retired_graph_thread_ids is None
            assert await workspace_counts(sessions, first_thread) == (0, 0, 0, 0)
            assert not await storage.exists(first_file)

    asyncio.run(asyncio.wait_for(scenario(), timeout=30))


def test_scheduled_cleanup_rotates_a_full_batch_of_failures(
    migrated_database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = LocalFileStorage(tmp_path / "files")
    session_id = "synthetic-cleanup-backlog"

    async def scenario():
        async with workspace_sessions(migrated_database) as sessions:
            run_ids = [UUID(int=i + 1) for i in range(DEFAULT_BATCH_LIMIT + 1)]
            threads = [graph_thread_id(run_id, 0, 0) for run_id in run_ids]
            healthy = threads[-1]
            async with sessions.begin() as db:
                db.add(Session(id=session_id))
                db.add_all(
                    Run(
                        id=run_id,
                        session_id=session_id,
                        status="failed",
                        retired_graph_thread_ids=[thread],
                    )
                    for run_id, thread in zip(run_ids, threads, strict=True)
                )
                await db.execute(
                    text(
                        "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint) "
                        "VALUES (:thread, 'checkpoint', '{}')"
                    ),
                    [{"thread": thread} for thread in threads],
                )
            keys = {
                thread: await storage.save(
                    session_id=thread, doc_id="output", filename="output.docx", content=b"draft"
                )
                for thread in threads
            }

            async def scheduled_pass():
                await reconcile_stale_runs_task(
                    {
                        "dao": SessionRunDAO(sessions),
                        "redis": AsyncMock(default_queue_name="test"),
                        "graph_workspace_storage": storage,
                    }
                )

            async def assert_pending(expected):
                async with sessions() as db:
                    marked = await db.execute(select(Run.id, Run.retired_graph_thread_ids))
                    assert {rid: ids for rid, ids in marked if ids is not None} == {
                        rid: [thread]
                        for rid, thread in zip(run_ids, threads, strict=True)
                        if thread in expected
                    }
                    assert (
                        set(await db.scalars(text("SELECT thread_id FROM checkpoints"))) == expected
                    )
                assert {t for t, key in keys.items() if await storage.exists(key)} == expected

            attempts = []
            delete_files = storage.delete_workspace_files

            async def fail_backlog(thread, *, keep):
                attempts.append(thread)
                if thread != healthy:
                    raise PermissionError("persistent synthetic failure")
                await delete_files(thread, keep=keep)

            with monkeypatch.context() as patch:
                patch.setattr(storage, "delete_workspace_files", fail_backlog)
                with pytest.raises(ExceptionGroup) as first:
                    await scheduled_pass()
                assert len(first.value.exceptions) == DEFAULT_BATCH_LIMIT
                assert attempts == threads[:-1]
                await assert_pending(set(threads))

                attempts.clear()
                with pytest.raises(ExceptionGroup) as second:
                    await scheduled_pass()
                assert len(second.value.exceptions) == DEFAULT_BATCH_LIMIT - 1
                assert len(attempts) == len(set(attempts)) == DEFAULT_BATCH_LIMIT
                assert attempts[0] == healthy
                await assert_pending(set(threads[:-1]))

            await scheduled_pass()
            await assert_pending(set())

    asyncio.run(scenario())
