"""Запуск графа воркером (ADR-0003, «Интерфейс с воркером»).

    async with postgres_graph(pool, deps=lambda store: default_deps(store, storage=storage)):
        turn = await run_turn(graph, session_id, run_id, message, files=[...])

Состояние графа хранит `AsyncPostgresSaver`, данные сессии (документы, замечания,
изменения) — `AsyncPostgresStore`, оба на общем пуле соединений. `run_turn` идемпотентен:
повтор того же вызова после сбоя воркера продолжает запуск с последнего шага или отдаёт уже
готовый итог. Граф для воркера — чёрный ящик: в `worker/tasks.py` достаточно вызвать
`run_turn` вместо заглушки бизнес-логики.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.errors import NodeCancelledError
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
    CancelCheck,
    EventCallback,
    TurnStream,
    check_cancelled,
    clean,
    current_stream,
    ready,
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
    check_cancel: CancelCheck | None = None,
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
    else:
        value = None  # продолжение с контрольной точки либо уже готовый ответ

    stream = TurnStream(on_event, check_cancel)
    token = current_stream.set(stream)
    try:
        await check_cancelled()
        if value is None and (state.interrupts or not state.next):
            result, interrupts = values, state.interrupts
        elif check_cancel is None and on_event is None:
            result = await graph.ainvoke(value, config)
            interrupts = result.get("__interrupt__")
        else:
            result = {}
            interrupts = ()
            async with aclosing(
                graph.astream(
                    value,
                    config,
                    stream_mode="values",
                    subgraphs=True,
                    version="v2",
                    durability="sync",
                )
            ) as chunks:
                async for chunk in chunks:
                    await check_cancelled()
                    if not chunk["ns"]:
                        result = chunk["data"]
                        interrupts = chunk.get("interrupts") or interrupts
            if isinstance(graph.checkpointer, WorkerCheckpointSaver):
                await graph.checkpointer.aprune([session_id])
        turn = _turn(result, interrupts)
        if on_event is not None:
            # В том числе восстановление между созданием вопроса и interrupt(),
            # либо между готовым ответом и записью в историю.
            if turn.question:
                kind = turn.question["type"]
                text = clean(turn.question["question"])
                turn.question = {**turn.question, "question": text}
            else:
                kind = result.get("reply_kind") or (
                    "qa" if result.get("kind") == "question" else "report"
                )
                text = clean(turn.reply or "")
                if turn.reply is not None:
                    turn.reply = text
            if stream.message is None and text:
                await ready(kind, text)
            if stream.message is not None:
                assert stream.message.text == text and stream.message.kind == kind
        return turn
    except NodeCancelledError as error:
        # LangGraph оборачивает CancelledError, поднятый самой проверкой внутри узла.
        if isinstance(error.__cause__, asyncio.CancelledError):
            raise error.__cause__ from None
        raise
    finally:
        current_stream.reset(token)


def _turn(values: dict[str, Any], interrupts: Any) -> Turn:
    files = values.get("files") or []
    if interrupts:
        return Turn(reply=None, question=interrupts[0].value, files=files)
    return Turn(reply=values.get("reply"), question=None, files=files)
