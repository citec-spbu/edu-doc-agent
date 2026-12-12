"""Очистка рабочих копий графа после отзыва поколения исполнителя."""

import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import func, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from edu_doc_agent.dao import DocumentDAO, LocalFileStorage, Run, SessionRunDAO
from edu_doc_agent.orchestration.output import save_output, write_guard
from edu_doc_agent.orchestration.session import connection_pool, setup_postgres
from edu_doc_agent.worker.reconciler import RunReconciler
from tests.integration.dao.support import Database

pytestmark = pytest.mark.integration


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
