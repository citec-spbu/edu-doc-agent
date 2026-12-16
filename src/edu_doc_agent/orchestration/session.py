"""Запуск графа воркером (ADR-0003, «Интерфейс с воркером»).

    async with postgres_graph(pool, deps=lambda store: default_deps(store, storage=storage)):
        turn = await run_turn(graph, session_id, run_id, message, files=[...])

Состояние графа хранит `AsyncPostgresSaver`, данные сессии (документы, замечания,
изменения) — `AsyncPostgresStore`, оба на общем пуле соединений. `run_turn` идемпотентен:
повтор того же вызова после сбоя воркера продолжает запуск с последнего шага или отдаёт уже
готовый итог. Граф для воркера — чёрный ящик: в `worker/tasks.py` достаточно вызвать
`run_turn` вместо заглушки бизнес-логики.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.base import BaseStore
from langgraph.store.postgres import AsyncPostgresStore
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.engine import make_url

from edu_doc_agent.config import Settings, get_settings
from edu_doc_agent.orchestration.deps import GraphDeps, default_deps
from edu_doc_agent.orchestration.graph import build_graph
from edu_doc_agent.orchestration.output import guard_graph_write
from edu_doc_agent.orchestration.state import (
    Action,
    InputFile,
    OutputFile,
    QuestionPayload,
    ResumeAnswer,
    make_input,
)
from edu_doc_agent.orchestration.streaming import (
    CheckProgress,
    EventCallback,
    cancel_check,
    check_progress,
    event_callback,
)

MAX_CONCURRENCY = 8  # параллельных веток проверки (вызовов LLM) в одном запуске
POOL_SIZE = MAX_CONCURRENCY + 2


class WorkerCheckpointSaver(AsyncPostgresSaver):
    aput = guard_graph_write(AsyncPostgresSaver.aput)
    aput_writes = guard_graph_write(AsyncPostgresSaver.aput_writes)
    aprune = guard_graph_write(AsyncPostgresSaver.aprune)


class WorkerStore(AsyncPostgresStore):
    aput = guard_graph_write(AsyncPostgresStore.aput)
    adelete = guard_graph_write(AsyncPostgresStore.adelete)


class RunStateError(RuntimeError):
    """Вызов не соответствует состоянию запуска: например, ответ, когда граф не ждёт ответа."""


def connection_string(settings: Settings | None = None) -> str:
    """Строка подключения psycopg из настроек `dao` (без драйвера SQLAlchemy)."""
    url = make_url((settings or get_settings()).database_connection_url)
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def connection_pool(conn_string: str | None = None) -> AsyncConnectionPool:
    """Пул соединений с параметрами, которые нужны LangGraph. Открывает его вызывающий:
    `async with connection_pool() as pool`."""
    return AsyncConnectionPool(
        conn_string or connection_string(),
        max_size=POOL_SIZE,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )


async def setup_postgres(pool: AsyncConnectionPool) -> None:
    """Таблицы LangGraph: один раз при развёртывании или в тестах."""
    await AsyncPostgresSaver(pool).setup()
    await AsyncPostgresStore(pool).setup()


@asynccontextmanager
async def postgres_graph(
    pool: AsyncConnectionPool | None = None,
    *,
    deps: Callable[[BaseStore], GraphDeps] = default_deps,
    setup: bool = False,
) -> AsyncIterator[CompiledStateGraph]:
    """Граф на PostgreSQL. `pool` — пул воркера (без него пул открывается здесь), `deps` —
    службы графа по хранилищу данных сессии: FileStorage воркера, модели, каталог правил."""
    if pool is None:
        async with connection_pool() as own:
            async with postgres_graph(own, deps=deps, setup=setup) as graph:
                yield graph
        return
    if setup:
        await setup_postgres(pool)
    yield build_graph(WorkerCheckpointSaver(pool), deps(WorkerStore(pool)))


@dataclass
class Turn:
    reply: str | None  # ответ пользователю, если запуск завершён
    question: QuestionPayload | None  # вопрос графа: run переходит в waiting_for_input
    # файлы запуска: протокол проверки, исправленные документы (в том числе до паузы)
    files: list[OutputFile] = field(default_factory=list)


async def run_turn(
    graph: CompiledStateGraph,
    session_id: str,
    run_id: str,
    message: str,
    *,
    files: list[InputFile] | None = None,
    files_are_snapshot: bool = False,
    action: Action | None = None,
    resume_seq: int = 0,
    check_cancel: Callable[[], Awaitable[None]] | None = None,
    on_event: EventCallback | None = None,
) -> Turn:
    """Один шаг запуска `run_id`. `resume_seq` = 0 — новый запрос `message`; вопрос
    прежнего запуска без ответа (запуск отменён) при этом снимается. `resume_seq` = N > 0 —
    номер шага с ответом пользователя. В нумерации возможны пропуски после сбоя постановки
    задачи в очередь.

    При повторе уже принятого шага граф продолжает работу с последнего сохранённого
    состояния или возвращает готовый итог (ответ либо следующий вопрос)."""
    config = {"configurable": {"thread_id": session_id}, "max_concurrency": MAX_CONCURRENCY}
    state = await graph.aget_state(config)
    values = state.values
    same_run = values.get("run_id") == run_id
    last_resume_seq = values.get("last_resume_seq", values.get("resumes", 0))
    if resume_seq and not same_run:
        raise RunStateError(f"ответ для запуска {run_id}, а в сессии запуск {values.get('run_id')}")
    value: Any
    if not same_run:
        value = make_input(
            run_id, message, action=action, files=files, files_are_snapshot=files_are_snapshot
        )
    elif resume_seq > last_resume_seq:
        if not state.interrupts:
            raise RunStateError(f"запуск {run_id} не ждёт ответа")
        answer: ResumeAnswer = {"message": message, "resume_seq": resume_seq}
        value = Command(resume=answer)
    elif state.next and not state.interrupts:
        value = None  # шаг не завершён: продолжить с последнего сохранённого состояния
    else:
        return _turn(values, state.interrupts)  # итог уже есть
    if check_cancel is None and on_event is None:
        result = await graph.ainvoke(value, config)
        return _turn(result, result.get("__interrupt__"))

    event_token = event_callback.set(on_event)
    cancel_token = cancel_check.set(check_cancel)
    progress_token = check_progress.set(CheckProgress())
    try:
        if check_cancel is not None:
            await check_cancel()
        result = {}
        interrupts = ()
        async with aclosing(
            graph.astream(
                value, config, stream_mode="values", subgraphs=True, version="v2", durability="sync"
            )
        ) as stream:
            async for chunk in stream:
                if check_cancel is not None:
                    await check_cancel()
                if not chunk["ns"]:
                    result = chunk["data"]
                    interrupts = chunk.get("interrupts") or interrupts
        # Фоновый checkpoint может понадобиться для повторной доставки до публикации.
        # Оставляем только состояние, нужное для продолжения этого шага или его копирования.
        if isinstance(graph.checkpointer, WorkerCheckpointSaver):
            await graph.checkpointer.aprune([session_id])
        return _turn(result, interrupts)
    finally:
        event_callback.reset(event_token)
        cancel_check.reset(cancel_token)
        check_progress.reset(progress_token)


def _turn(values: dict[str, Any], interrupts: Any) -> Turn:
    files = values.get("files") or []
    if interrupts:
        return Turn(reply=None, question=interrupts[0].value, files=files)
    return Turn(reply=values.get("reply"), question=None, files=files)
