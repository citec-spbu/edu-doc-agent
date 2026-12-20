"""Задача-заглушка и подключение конфигурации к настоящему ARQ."""

import asyncio
import importlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from arq.worker import create_worker

from edu_doc_agent.api import dependencies
from edu_doc_agent.config import Settings
from edu_doc_agent.orchestration.session import Turn
from edu_doc_agent.worker import graph_adapter
from edu_doc_agent.worker.outcomes import WaitingForInputOutcome
from tests.fakes import InMemorySessionRunDAO


@pytest.fixture
def tasks() -> ModuleType:
    # Импорт после isolated_app: worker читает настройки при импорте пакета.
    return importlib.import_module("edu_doc_agent.worker.tasks")


@pytest.fixture
def runner_module() -> ModuleType:
    return importlib.import_module("edu_doc_agent.worker.runner")


def _worker_ctx(dao: InMemorySessionRunDAO, **extra: object) -> dict[str, object]:
    return {
        "dao": dao,
        "graph": object(),
        "document_dao": object(),
        "message_dao": object(),
        "storage": object(),
        **extra,
    }


@asynccontextmanager
async def _fake_postgres_graph(*args, **kwargs):
    yield object()


def test_graph_adapter_serializes_edit_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    question = {
        "type": "confirmation",
        "question": "Применить изменение?",
        "options": ["Применить", "Отклонить"],
        "change_id": "change",
    }
    monkeypatch.setattr(
        graph_adapter,
        "run_turn",
        AsyncMock(
            return_value=Turn(
                reply=None, question={**question, "edits": ["Правка\x00 1", "Правка 2"]}
            )
        ),
    )
    run = Mock(
        status="running",
        resume_seq=0,
        reconcile_attempts=0,
        cancel_requested_at=None,
        stream_attempt=0,
        input_message="Исправь документ",
        action=None,
    )
    dao = Mock(
        get_run=AsyncMock(return_value=run),
        prepare_graph_step=AsyncMock(return_value="thread"),
    )
    adapter = graph_adapter.GraphSessionAdapter(
        graph=Mock(),
        dao=dao,
        document_dao=Mock(list_by_session=AsyncMock(return_value=[])),
        message_dao=Mock(),
        storage=Mock(),
    )

    outcome = asyncio.run(adapter("session", run_id=uuid4()))
    assert isinstance(outcome, WaitingForInputOutcome)
    assert outcome.question.to_dict() == {**question, "edits": ["Правка 1", "Правка 2"]}


def test_task_waits_and_returns_identifiers(
    tasks: ModuleType,
    runner_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    before_work: list[logging.LogRecord] = []

    async def work(session_id: str) -> None:
        before_work.extend(caplog.records)

    logic = AsyncMock(side_effect=work)
    monkeypatch.setattr(tasks, "GraphSessionAdapter", lambda **_: logic)
    dao = InMemorySessionRunDAO()

    async def scenario():
        run = await dao.create_queued_run("synthetic-session")
        result = await tasks.process_session_task(
            _worker_ctx(dao, job_id="synthetic-job"), "synthetic-session", str(run.id)
        )
        return run, result

    with caplog.at_level(logging.INFO, logger=runner_module.__name__):
        run, result = asyncio.run(scenario())

    assert result == {
        "status": "completed",
        "session_id": "synthetic-session",
        "run_id": str(run.id),
    }
    assert run.status == "completed"
    logic.assert_awaited_once_with("synthetic-session")
    for phase in (before_work, caplog.records[len(before_work) :]):
        assert any(
            record.name == runner_module.__name__
            and record.levelno == logging.INFO
            and "synthetic-session" in record.getMessage()
            and str(run.id) in record.getMessage()
            for record in phase
        )


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        pytest.param(RuntimeError("synthetic failure"), "failed", id="error"),
        pytest.param(asyncio.CancelledError(), "queued", id="cancellation"),
    ],
)
def test_task_propagates_error_or_cancellation(
    tasks: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    expected_status: str,
) -> None:
    logic = AsyncMock(side_effect=error)
    monkeypatch.setattr(tasks, "GraphSessionAdapter", lambda **_: logic)
    dao = InMemorySessionRunDAO()

    async def scenario():
        run = await dao.create_queued_run("synthetic-session")
        # Ошибка/отмена должна выйти к ARQ, а не превратиться в completed.
        with pytest.raises(type(error)):
            await tasks.process_session_task(_worker_ctx(dao), "synthetic-session", str(run.id))
        return run

    run = asyncio.run(scenario())
    # failed при ошибке; queued при отмене на первой попытке (ARQ сделает retry)
    assert run.status == expected_status


def test_arq_loads_the_registered_task_and_execution_limits(tasks: ModuleType) -> None:
    module = importlib.import_module("edu_doc_agent.worker.settings")
    package = importlib.import_module("edu_doc_agent.worker")

    async def scenario() -> None:
        worker = create_worker(module.WorkerSettings, handle_signals=False)
        assert worker.functions["process_session_task"].coroutine is tasks.process_session_task
        assert worker.job_timeout_s == 600
        assert worker.max_tries == 3
        assert worker.redis_settings == module.settings.arq_redis_settings
        assert worker.on_startup is module.startup
        assert worker.on_shutdown is module.shutdown
        assert worker.on_job_start is module.job_start
        assert len(worker.cron_jobs) == 1
        recovery_cron = worker.cron_jobs[0]
        assert recovery_cron.coroutine is tasks.reconcile_stale_runs_task
        assert recovery_cron.run_at_startup is True

    asyncio.run(scenario())
    assert package.WorkerSettings is module.WorkerSettings


def test_worker_lifecycle_hooks_configure_logging(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tasks: ModuleType
) -> None:
    module = importlib.import_module("edu_doc_agent.worker.settings")
    monkeypatch.setattr(module, "get_settings", lambda: Settings(_env_file=None, log_level="DEBUG"))
    monkeypatch.setattr(module, "postgres_graph", _fake_postgres_graph)
    basic_config = Mock()
    monkeypatch.setattr(module.logging, "basicConfig", basic_config)
    context = {"redis": "synthetic-pool"}

    async def scenario() -> None:
        await module.startup(context)
        assert any(
            record.name == module.__name__ and record.levelno == logging.INFO
            for record in caplog.records
        )
        caplog.clear()
        await module.shutdown(context)
        assert any(
            record.name == module.__name__ and record.levelno == logging.INFO
            for record in caplog.records
        )

    with caplog.at_level(logging.INFO, logger=module.__name__):
        asyncio.run(scenario())

    assert any(call.kwargs.get("level") == "DEBUG" for call in basic_config.call_args_list)


def test_api_provider_and_worker_startup_share_configured_storage(
    tasks: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = importlib.import_module("edu_doc_agent.worker.settings")
    settings = Settings(_env_file=None, storage_dir=tmp_path / "configured-storage")
    monkeypatch.setattr(dependencies, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    graph_factory = Mock(side_effect=_fake_postgres_graph)
    monkeypatch.setattr(module, "postgres_graph", graph_factory)

    async def scenario() -> None:
        api_storage = dependencies.get_file_storage()
        context: dict[str, object] = {}
        await module.WorkerSettings.on_startup(context)
        try:
            worker_storage = context["storage"]
            key = await api_storage.save(
                session_id="synthetic",
                doc_id="report",
                filename="report.docx",
                content=b"report",
            )

            assert (settings.storage_dir / key).is_file()
            assert await worker_storage.read(key) == b"report"
        finally:
            await module.WorkerSettings.on_shutdown(context)

    asyncio.run(scenario())
    graph_factory.assert_called_once()
    assert not graph_factory.call_args.kwargs.get("setup", False)
