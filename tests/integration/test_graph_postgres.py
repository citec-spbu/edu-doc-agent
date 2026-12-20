"""Граф на PostgreSQL: общий пул для состояния графа и данных сессии, пауза и ответ."""

import asyncio
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from langchain_core.messages import HumanMessage
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from edu_doc_agent.dao import DocumentDAO, LocalFileStorage, MessageDAO, Run, SessionRunDAO
from edu_doc_agent.dao.graph_workspaces import graph_thread_id
from edu_doc_agent.orchestration import graph as graph_module
from edu_doc_agent.orchestration.deps import GraphDeps
from edu_doc_agent.orchestration.output import save_output, write_guard
from edu_doc_agent.orchestration.session import connection_pool, postgres_graph, run_turn
from edu_doc_agent.worker.graph_adapter import GraphSessionAdapter
from edu_doc_agent.worker.reconciler import RunReconciler
from edu_doc_agent.worker.runner import SessionRunner
from tests.integration.dao.support import Database

sys.path.insert(0, str(Path(__file__).parents[1] / "unit" / "orchestration"))
from graph_helpers import RULES_DIR, Ingestor, Models, decision, inputs, rpd  # noqa: E402

pytestmark = pytest.mark.integration


def test_paused_run_resumes_from_postgres(database: Database, tmp_path: Path) -> None:
    models = Models(
        orchestrator=[
            decision(kind="unclear", question="Какие дисциплины проверить?", options=["Все"]),
            decision(kind="check"),
        ]
    )
    ingestor = Ingestor({"a.md": ("rpd", rpd(title="Физика"))})
    conn = database.url.set(drivername="postgresql").render_as_string(hide_password=False)
    for _ in range(2):
        initialized = subprocess.run(
            [sys.executable, "-m", "edu_doc_agent.orchestration.init_db"],
            cwd=tmp_path,
            env={"DATABASE_URL": conn},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert initialized.returncode == 0, initialized.stderr

    def deps(store) -> GraphDeps:
        return GraphDeps(models=models, store=store, ingestor=ingestor, rules_dir=RULES_DIR)

    async def scenario():
        events = []

        async def collect(event):
            events.append(event)

        async with connection_pool(conn) as pool:
            async with postgres_graph(pool, deps=deps) as graph:
                paused = await run_turn(graph, "s1", "r1", "проверь", files=inputs("a.md"))
            # новый граф на том же пуле — как другой процесс воркера после паузы
            async with postgres_graph(pool, deps=deps) as graph:
                replay = await run_turn(graph, "s1", "r1", "проверь", on_event=collect)
                assert replay == paused and replay.question
                start, block = events
                assert start.type == "message_start" and start.kind == "clarification"
                assert block.type == "token" and block.message_id == start.message_id
                assert block.delta == replay.question["question"]
                assert len(models.calls("orchestrator")) == 1
                done = await run_turn(graph, "s1", "r1", "Все", resume_seq=1)
        return paused, done

    paused, done = asyncio.run(scenario())

    assert paused.question is not None and paused.question["type"] == "clarification"
    assert done.question is None and "Итог:" in (done.reply or "")
    assert ingestor.paths == ["a.md"]  # документ обработан один раз


def test_worker_cancels_orchestrator_and_next_run_uses_published_state(
    migrated_database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = migrated_database.url
    conn = source.set(drivername="postgresql").render_as_string(hide_password=False)
    storage = LocalFileStorage(tmp_path)
    models = Models(
        orchestrator=[
            decision(kind="unclear", question="Какие дисциплины проверить?", options=["Все"]),
            decision(kind="check"),
            decision(kind="check"),
        ]
    )
    decide = graph_module.decide
    staged = []

    async def scenario() -> None:
        engine = create_async_engine(source)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        dao = SessionRunDAO(sessions)
        documents = DocumentDAO(sessions)
        messages = MessageDAO(sessions)
        entered, interrupted = asyncio.Event(), asyncio.Event()

        async def block_orchestration(model, state, *args, **kwargs):
            if state["message"] == "Отменяемый запрос":
                staged.append(
                    await save_output(
                        storage,
                        session_id=cancelled_thread,
                        doc_id="test-report",
                        filename="test.docx",
                        content=b"unpublished",
                    )
                )
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    interrupted.set()
            return await decide(model, state, *args, **kwargs)

        monkeypatch.setattr(graph_module, "decide", block_orchestration)
        try:
            async with (
                connection_pool(conn) as pool,
                postgres_graph(
                    pool,
                    deps=lambda store: GraphDeps(models=models, store=store, rules_dir=RULES_DIR),
                    setup=True,
                ) as graph,
            ):
                adapter = GraphSessionAdapter(
                    graph=graph,
                    dao=dao,
                    document_dao=documents,
                    message_dao=messages,
                    storage=storage,
                )
                runner = SessionRunner(dao, workspace_storage=storage)
                session_id = "synthetic"
                previous = await dao.create_queued_run(session_id, input_message="Первый запрос")
                result = await runner.execute(session_id, previous.id, adapter)
                assert result["status"] == "waiting_for_input"
                paused = await dao.get_run(session_id, previous.id)
                resumed = await dao.resume_waiting_run(
                    session_id,
                    previous.id,
                    answer="Все",
                    question_id=UUID(paused.pending_question_with_id["question_id"]),
                )
                result = await runner.execute(
                    session_id,
                    previous.id,
                    adapter,
                    is_resume=True,
                    resume_seq=resumed.run.resume_seq,
                )
                assert result["status"] == "completed"

                target = await dao.create_queued_run(session_id, input_message="Отменяемый запрос")
                cancelled_thread = graph_thread_id(target.id, 0, 0)
                task = asyncio.create_task(runner.execute(session_id, target.id, adapter))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    assert (await dao.cancel_run(session_id, target.id)).status == "running"
                    assert (await asyncio.wait_for(task, timeout=5))["status"] == "cancelled"
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                assert interrupted.is_set()
                assert staged and not await storage.exists(staged[0])
                assert await documents.list_by_run(session_id, target.id) == []
                assert not (
                    await graph.aget_state(
                        {
                            "configurable": {
                                "thread_id": cancelled_thread,
                            }
                        }
                    )
                ).values

                fresh = await dao.create_queued_run(session_id, input_message="Новый запрос")
                assert (await runner.execute(session_id, fresh.id, adapter))[
                    "status"
                ] == "completed"
                state = await graph.aget_state(
                    {
                        "configurable": {
                            "thread_id": graph_thread_id(fresh.id, 0, 0),
                        }
                    }
                )
                assert [
                    m.content for m in state.values["messages"] if isinstance(m, HumanMessage)
                ] == [
                    "Первый запрос",
                    "Все",
                    "Новый запрос",
                ]

                crashed = await dao.create_queued_run(session_id)
                assert await dao.claim_run_for_execution(crashed.id) == 0
                abandoned = await dao.prepare_graph_step(crashed.id, 0, 0)
                assert abandoned is not None
                abandoned_config = {"configurable": {"thread_id": abandoned}}
                orphan = await storage.save(
                    session_id=abandoned, doc_id="orphan", filename="test.docx", content=b"test"
                )
                await dao.cancel_run(session_id, crashed.id)
                async with sessions() as db:
                    await db.execute(
                        update(Run)
                        .where(Run.id == crashed.id)
                        .values(last_heartbeat_at=func.clock_timestamp() - timedelta(minutes=5))
                    )
                    await db.commit()
                report = await RunReconciler(
                    dao=dao, redis=AsyncMock(default_queue_name="test"), workspace_storage=storage
                ).reconcile()
                assert report.cancelled_count == 1
                assert not await storage.exists(orphan)

                token = write_guard.set(lambda: dao.guard_graph_write(crashed.id, 0, 0))
                try:
                    with pytest.raises(asyncio.CancelledError):
                        await graph.aupdate_state(
                            abandoned_config, {"reply": "Поздний ответ"}, as_node="reporter"
                        )
                finally:
                    write_guard.reset(token)
                assert not (await graph.aget_state(abandoned_config)).values
        finally:
            await engine.dispose()

    asyncio.run(asyncio.wait_for(scenario(), timeout=25))
