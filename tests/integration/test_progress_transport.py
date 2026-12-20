"""Реальные PostgreSQL, Redis Lua/PubSub и ASGI. Только синтетические запуски."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from arq import create_pool
from arq.connections import RedisSettings
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from edu_doc_agent.api import sse
from edu_doc_agent.api.dependencies import (
    get_document_dao,
    get_message_dao,
    get_pubsub_redis,
    get_session_run_dao,
)
from edu_doc_agent.dao import DocumentDAO, LocalFileStorage, MessageDAO, Run, SessionRunDAO
from edu_doc_agent.events import (
    MessageStartEvent,
    RunEventEnvelope,
    RunStreamState,
    TokenEvent,
    make_stage_event,
    make_terminal_event,
    run_events_channel,
    run_stream_state_key,
)
from edu_doc_agent.llm import FakeChatModel
from edu_doc_agent.main import app
from edu_doc_agent.orchestration.deps import GraphDeps
from edu_doc_agent.orchestration.session import (
    Turn,
    connection_pool,
    postgres_graph,
    setup_postgres,
)
from edu_doc_agent.worker import RunReconciler, SessionRunner
from edu_doc_agent.worker.events import (
    STREAM_STATE_TTL_SECONDS,
    RunEventPublisher,
    _fenced_publish,
    publish_terminal_event,
)
from edu_doc_agent.worker.graph_adapter import GraphSessionAdapter

sys.path.insert(0, str(Path(__file__).parents[1] / "unit" / "orchestration"))
from graph_helpers import RULES_DIR, Ingestor, Models, ask, call, decision, rpd  # noqa: E402

pytestmark = pytest.mark.integration

TERMINAL_EVENTS = ("done", "waiting_for_input", "failed", "cancelled")


@pytest.fixture
def redis_dsn():
    dsn = os.environ.get("TEST_REDIS_URL")
    if not dsn:
        pytest.skip("Нужен отдельный TEST_REDIS_URL")
    return dsn


async def snapshot(redis, run_id):
    return RunStreamState.model_validate_json(
        await redis.hget(run_stream_state_key(run_id), "payload")
    )


def test_lua_sequence_ttl_and_message_fencing(redis_dsn):
    async def scenario():
        run_id = uuid4()
        key = run_stream_state_key(run_id)
        async with Redis.from_url(redis_dsn) as redis:

            async def send(event, step=0, gen=0, attempt=1):
                return await _fenced_publish(
                    redis=redis,
                    run_id=run_id,
                    resume_seq=step,
                    generation=gen,
                    attempt=attempt,
                    event=event,
                )

            try:
                start = MessageStartEvent(message_id="a", kind="qa")
                token = TokenEvent(message_id="a", delta="Текст")
                stage = make_stage_event("qa")
                assert not await send(token)
                assert await send(stage)
                assert await send(start)
                assert await send(token)
                assert (await snapshot(redis, run_id)).reply_buffer == "Текст"
                assert await send(start)
                assert (await snapshot(redis, run_id)).reply_buffer == ""
                await redis.expire(key, 5)
                assert await send(MessageStartEvent(message_id="b", kind="error"))
                assert not await send(token)
                state = await snapshot(redis, run_id)
                assert state.last_seq == 5 and state.stage == stage
                assert state.message_start.message_id == "b"
                assert (
                    STREAM_STATE_TTL_SECONDS - 2 <= await redis.ttl(key) <= STREAM_STATE_TTL_SECONDS
                )
                assert await send(start, attempt=2)
                assert not await send(make_terminal_event("done"))
                state = await snapshot(redis, run_id)
                assert state.last_seq == 1 and state.stage is None and state.attempt == 2
                assert await send(make_terminal_event("waiting_for_input"), attempt=2)
                assert not await send(token, attempt=2)
                assert await send(make_terminal_event("cancelled"), attempt=2)
                assert await send(stage, gen=1)
                assert not await send(start, attempt=100)
                assert await send(start, step=1)
                assert not await send(make_terminal_event("failed"), gen=100)
                assert (await snapshot(redis, run_id)).last_seq == 1
            finally:
                await redis.delete(key)

    asyncio.run(scenario())


@asynccontextmanager
async def transport(database, dsn, monkeypatch, *, action="qa", session_id="synthetic"):
    conn = database.url.set(drivername="postgresql").render_as_string(hide_password=False)
    async with connection_pool(conn) as pool:
        await setup_postgres(pool)
    engine = create_async_engine(database.url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dao = SessionRunDAO(sessions)
    run = await dao.create_queued_run(session_id, action=action)
    redis = await create_pool(RedisSettings.from_dsn(dsn), default_queue_name=f"transport:{run.id}")
    messages = MessageDAO(sessions)
    monkeypatch.setitem(app.dependency_overrides, get_session_run_dao, lambda: dao)
    monkeypatch.setitem(app.dependency_overrides, get_document_dao, lambda: DocumentDAO(sessions))
    monkeypatch.setitem(app.dependency_overrides, get_message_dao, lambda: messages)
    monkeypatch.setitem(app.dependency_overrides, get_pubsub_redis, lambda: redis)
    try:
        yield dao, run, sessions, redis
    finally:
        await redis.delete(run_stream_state_key(run.id))
        await redis.aclose(close_connection_pool=True)
        await engine.dispose()


async def claim(dao, run, redis, *, interval=0.075):
    assert await dao.claim_run_for_execution(run.id) == 0
    current = await dao.get_run(run.session_id, run.id)
    thread = await dao.prepare_graph_step(run.id, 0, 0)
    assert thread
    return RunEventPublisher(
        redis=redis,
        dao=dao,
        run_id=run.id,
        resume_seq=0,
        generation=0,
        attempt=current.stream_attempt,
        stop=asyncio.Event(),
        lease_valid=lambda: True,
        flush_interval=interval,
    )


class StreamingChat(FakeChatModel):
    """Приватные ответы через ainvoke и настоящий BaseChatModel.astream для публичных дельт."""

    scripts: list[list[Any]] = []
    streams: list[list[Any]] = []

    async def _astream(self, messages, **kwargs):
        self.streams.append(list(messages))
        for item in self.scripts.pop(0):
            if isinstance(item, asyncio.Event):
                await item.wait()
            elif isinstance(item, BaseException):
                raise item
            else:
                yield ChatGenerationChunk(message=AIMessageChunk(content=str(item)))


@asynccontextmanager
async def graph_runtime(database, models, *, ingestor=None, storage=None):
    conn = database.url.set(drivername="postgresql").render_as_string(hide_password=False)
    async with connection_pool(conn) as pool:
        async with postgres_graph(
            pool,
            deps=lambda store: GraphDeps(
                models=models,
                store=store,
                ingestor=ingestor or Ingestor({}),
                rules_dir=RULES_DIR,
                storage=storage,
            ),
        ) as graph:
            yield graph


def graph_adapter(graph, dao, sessions, storage, redis):
    return GraphSessionAdapter(
        graph=graph,
        dao=dao,
        document_dao=DocumentDAO(sessions),
        message_dao=MessageDAO(sessions),
        storage=storage,
        redis=redis,
    )


def _parse_sse(frame: str) -> tuple[str, dict[str, Any], str | None]:
    event = data = event_id = None
    for line in frame.splitlines():
        if line.startswith("event: "):
            event = line.removeprefix("event: ")
        elif line.startswith("data: "):
            data = json.loads(line.removeprefix("data: "))
        elif line.startswith("id: "):
            event_id = line.removeprefix("id: ")
    assert event is not None and data is not None
    return event, data, event_id


async def next_sse(subscriber: Subscriber) -> tuple[str, dict[str, Any], str | None]:
    while True:
        frame = await asyncio.wait_for(subscriber.frames.get(), 3)
        if not frame.startswith(":"):
            return _parse_sse(frame)


@dataclass
class SSETrace:
    events: list[tuple[str, dict[str, Any], str | None]] = field(default_factory=list)
    message_id: str | None = None
    text: str = ""
    starts: list[dict[str, Any]] = field(default_factory=list)

    def add(self, event: str, data: dict[str, Any], event_id: str | None) -> None:
        self.events.append((event, data, event_id))
        if event == "message_start":
            self.message_id = data["message_id"]
            self.text = ""
            self.starts.append(data)
        elif event == "token":
            assert self.message_id == data["message_id"]
            assert data["delta"] and "\x00" not in data["delta"]
            self.text += data["delta"]


async def read_until(
    subscriber: Subscriber, trace: SSETrace, wanted: str
) -> tuple[str, dict[str, Any], str | None]:
    while True:
        event, data, event_id = await next_sse(subscriber)
        trace.add(event, data, event_id)
        if event == wanted:
            return event, data, event_id
        if event in TERMINAL_EVENTS:
            raise AssertionError(f"Получен {event} до {wanted}: {data}")


async def read_terminal(
    subscriber: Subscriber, trace: SSETrace
) -> tuple[str, dict[str, Any], str | None]:
    while True:
        event, data, event_id = await next_sse(subscriber)
        trace.add(event, data, event_id)
        if event in TERMINAL_EVENTS:
            return event, data, event_id


def test_same_job_redelivery_preserves_workspace_but_fences_old_publisher(
    migrated_database, redis_dsn, monkeypatch
):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (dao, run, _, redis):
            assert run.stream_attempt == 0
            old = await claim(dao, run, redis)
            first = await dao.get_run(run.session_id, run.id)
            assert first.stream_attempt == 1
            assert await dao.claim_run_for_execution(run.id) is None
            start = MessageStartEvent(message_id="old", kind="qa")
            await old.emit(start)
            await old.emit(TokenEvent(message_id="old", delta="старый"))
            assert await dao.requeue_running_run(run.id)
            new = await claim(dao, run, redis)
            current = await dao.get_run(run.session_id, run.id)
            assert current.stream_attempt == 2 and current.reconcile_attempts == 0
            assert current.active_graph_thread_id == first.active_graph_thread_id
            with pytest.raises(asyncio.CancelledError):
                await old.emit(make_stage_event("report"))
            assert (await snapshot(redis, run.id)).last_seq == 2
            # Старая попытка всё ещё лежит в Redis в момент подключения.
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            async with Subscriber(path) as subscriber:
                await new.emit(make_stage_event("ingest"))
                assert (await subscriber.read("stage", "0:0:2:1"))["stage"] == "ingest"
            state = await snapshot(redis, run.id)
            assert state.attempt == 2 and state.last_seq == 1
            assert state.reply_buffer == "" and state.message_start is None
            await old.aclose()
            await new.aclose()

    asyncio.run(scenario())


def test_cancellation_serializes_with_eval_and_stops_next_batch(
    migrated_database, redis_dsn, monkeypatch
):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (
            dao,
            run,
            sessions,
            redis,
        ):
            pub = await claim(dao, run, redis, interval=60)
            await pub.emit(MessageStartEvent(message_id="a", kind="qa"))
            original = redis.eval
            cancel = None

            async def racing_eval(*args):
                nonlocal cancel
                # Убеждаемся, что FOR SHARE уже удерживается, без ожидания по таймеру.
                async with sessions() as contender:
                    with pytest.raises(OperationalError) as blocked:
                        await contender.execute(
                            text("SELECT id FROM runs WHERE id=:id FOR UPDATE NOWAIT"),
                            {"id": run.id},
                        )
                    assert blocked.value.orig.sqlstate == "55P03"
                cancel = asyncio.create_task(dao.cancel_run(run.session_id, run.id))
                await asyncio.sleep(0)
                assert not cancel.done()
                return await original(*args)

            monkeypatch.setattr(redis, "eval", racing_eval)
            await pub.emit(TokenEvent(message_id="a", delta="до"))
            assert (await asyncio.wait_for(cancel, 1)).cancel_requested_at
            await pub.emit(TokenEvent(message_id="a", delta="после"))
            with pytest.raises(asyncio.CancelledError):
                await pub.flush()
            await pub.aclose()
            assert (await snapshot(redis, run.id)).reply_buffer == "до"

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["available", "unavailable", "absent"])
def test_adapter_persistence_and_commit_before_terminal(
    migrated_database, redis_dsn, monkeypatch, mode
):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (
            dao,
            run,
            sessions,
            redis,
        ):
            messages = MessageDAO(sessions)
            original = redis.eval
            observations = []
            if mode == "unavailable":
                # Реальная ошибка EVAL (WRONGTYPE) на ключе только этого запуска.
                await redis.set(run_stream_state_key(run.id), "invalid", ex=30)

            async def evaluate(*args):
                current = await dao.get_run(run.session_id, run.id)
                observations.append(
                    (json.loads(args[-2])["type"], current.status, current.stream_attempt)
                )
                return await original(*args)

            async def turn(*args, on_event, check_cancel, **kwargs):
                assert on_event is not None
                await check_cancel()
                await on_event(MessageStartEvent(message_id="m", kind="qa"))
                for part in ("А", "Б", "В"):
                    await on_event(TokenEvent(message_id="m", delta=part))
                return Turn(reply="АБВ", question=None)

            monkeypatch.setattr(redis, "eval", evaluate)
            monkeypatch.setattr("edu_doc_agent.worker.graph_adapter.run_turn", turn)
            client = None if mode == "absent" else redis
            adapter = GraphSessionAdapter(
                graph=None,
                dao=dao,
                message_dao=messages,
                document_dao=DocumentDAO(sessions),
                storage=None,
                redis=client,
            )
            result = await SessionRunner(dao, redis=client).execute(run.session_id, run.id, adapter)
            assert result["status"] == "completed"
            assert (
                await messages.get_message_content(
                    session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                )
                == "АБВ"
            )
            if mode == "available":
                state = await snapshot(redis, run.id)
                assert state.reply_buffer == "АБВ" and state.terminal.type == "done"
                assert observations == [
                    ("message_start", "running", 1),
                    ("token", "running", 1),
                    ("token", "running", 1),
                    ("done", "completed", 1),
                ]
            elif mode == "unavailable":
                assert observations == [("message_start", "running", 1), ("done", "completed", 1)]
            else:
                assert observations == []

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["queued", "running", "cancelled"])
def test_reconciler_publishes_committed_terminal(
    migrated_database, redis_dsn, monkeypatch, outcome
):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (
            dao,
            run,
            sessions,
            redis,
        ):
            if outcome != "queued":
                assert await dao.claim_run_for_execution(run.id) == 0
            if outcome == "cancelled":
                await dao.cancel_run(run.session_id, run.id)
            async with sessions.begin() as db:
                past = func.clock_timestamp() - timedelta(minutes=10)
                await db.execute(
                    update(Run)
                    .where(Run.id == run.id)
                    .values(updated_at=past, last_heartbeat_at=past)
                )
            report = await RunReconciler(dao=dao, redis=redis, max_reconcile_attempts=0).reconcile()
            assert report.cancelled_count + report.failed_count == 1
            state = await snapshot(redis, run.id)
            stored = await dao.get_run(run.session_id, run.id)
            assert (
                state.terminal.type
                == stored.status
                == ("cancelled" if outcome == "cancelled" else "failed")
            )
            assert state.attempt == stored.stream_attempt

    asyncio.run(scenario())


class Subscriber:
    """ASGI-клиент без буферизации HTTP-ответа до закрытия соединения."""

    def __init__(self, path):
        self.path = path
        self.frames = asyncio.Queue()
        self.disconnect = asyncio.Event()

    async def __aenter__(self):
        async def receive():
            await self.disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                await self.frames.put(message["status"])
            elif message.get("body"):
                await self.frames.put(message["body"].decode())

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "method": "GET",
            "path": self.path,
            "headers": [],
            "query_string": b"",
        }
        self.task = asyncio.create_task(app(scope, receive, send))
        assert await asyncio.wait_for(self.frames.get(), 3) == 200
        return self

    async def read(self, event, seq=None):
        frame = await asyncio.wait_for(self.frames.get(), 3)
        assert f"event: {event}\n" in frame
        if seq is not None:
            assert frame.startswith(f"id: {seq}\n")
        else:
            assert not frame.startswith("id:")
        return json.loads(frame.split("data: ")[1])

    async def __aexit__(self, *args):
        self.disconnect.set()
        await asyncio.wait_for(self.task, 3)


def test_live_sse_reconnect_gap_redelivery_and_lost_terminal(
    migrated_database, redis_dsn, monkeypatch
):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (dao, run, _, redis):
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            pub = await claim(dao, run, redis)
            channel = run_events_channel(run.id)
            stage = make_stage_event("qa")
            start = MessageStartEvent(message_id="a", kind="qa")
            await pub.emit(stage)
            async with Subscriber(path) as live:
                await live.read("stage", "0:0:1:1")
                await pub.emit(start)
                await live.read("message_start", "0:0:1:2")
                original = redis.hmget

                async def concurrent(*args):
                    monkeypatch.setattr(redis, "hmget", original)
                    assert (await redis.pubsub_numsub(channel))[0][1] == 2
                    await pub.emit(TokenEvent(message_id="a", delta="А"))
                    return await original(*args)

                monkeypatch.setattr(redis, "hmget", concurrent)
                async with Subscriber(path) as second:
                    await second.read("stage")
                    await second.read("message_start")
                    assert (await second.read("token", "0:0:1:3"))["delta"] == "А"
                    assert (await live.read("token", "0:0:1:3"))["delta"] == "А"
                    duplicate = RunEventEnvelope(
                        run_id=str(run.id),
                        resume_seq=0,
                        generation=0,
                        attempt=1,
                        seq=3,
                        event=TokenEvent(message_id="a", delta="А"),
                    )
                    await redis.publish(channel, duplicate.model_dump_json())
                    await pub.emit(TokenEvent(message_id="a", delta="Б"))
                    await pub.flush()
                    for subscriber in (live, second):
                        assert (await subscriber.read("token", "0:0:1:4"))["delta"] == "Б"
                    # Имитируем потерю сообщения Pub/Sub, сохраняя реальный снимок Lua.
                    state = await snapshot(redis, run.id)
                    state.last_seq += 1
                    state.reply_buffer += "В"
                    await redis.hset(
                        run_stream_state_key(run.id),
                        mapping={"last_seq": state.last_seq, "payload": state.model_dump_json()},
                    )
                    await pub.emit(TokenEvent(message_id="a", delta="Г"))
                    await pub.flush()
                    for subscriber in (live, second):
                        await subscriber.read("stage")
                        await subscriber.read("message_start")
                        assert (await subscriber.read("token", "0:0:1:6"))["delta"] == "АБВГ"
                assert (await redis.pubsub_numsub(channel))[0][1] == 1
                await pub.aclose()
                assert await dao.requeue_running_run(run.id)
                new = await claim(dao, run, redis)
                await new.emit(MessageStartEvent(message_id="b", kind="qa"))
                assert (await live.read("message_start", "0:0:2:1"))["message_id"] == "b"
                stale = duplicate.model_copy(
                    update={"seq": 7, "event": make_terminal_event("failed")}
                )
                await redis.publish(channel, stale.model_dump_json())
                await new.emit(TokenEvent(message_id="b", delta="Х"))
                await live.read("token", "0:0:2:2")
                await new.aclose()
                assert await dao.mark_run_completed(run.id, reply="Хвост")
                # Без терминальной публикации идентификатор не подтверждён.
                reset = await live.read("message_start")
                assert reset["message_id"] != "b"
                assert (
                    await live.read("token")
                    == TokenEvent(message_id=reset["message_id"], delta="Хвост").model_dump()
                )
                await live.read("done", "0:0:2:3")
                await asyncio.wait_for(live.task, 2)
            assert (await redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("saved", ["Общий ответ", "Другой текст", "Общий"])
def test_lost_replacement_start_resets_live_and_reconnected_clients(
    migrated_database, redis_dsn, monkeypatch, saved
):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (
            dao,
            run,
            sessions,
            redis,
        ):
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            original = redis.eval
            failed = asyncio.Event()
            resume = asyncio.Event()

            async def lose_replacement(*args):
                event = json.loads(args[-2])
                if event["type"] == "message_start" and event["message_id"] == "retry":
                    failed.set()
                    raise RedisConnectionError("synthetic")
                return await original(*args)

            async def turn(*args, on_event, **kwargs):
                await on_event(MessageStartEvent(message_id="old", kind="qa"))
                await on_event(TokenEvent(message_id="old", delta="Общий"))
                await on_event(MessageStartEvent(message_id="retry", kind="qa"))
                await on_event(TokenEvent(message_id="retry", delta=saved))
                await resume.wait()
                return Turn(reply=saved, question=None)

            monkeypatch.setattr(redis, "eval", lose_replacement)
            monkeypatch.setattr("edu_doc_agent.worker.graph_adapter.run_turn", turn)
            adapter = graph_adapter(None, dao, sessions, None, redis)
            async with Subscriber(path) as live:
                task = asyncio.create_task(
                    SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                )
                try:
                    await asyncio.wait_for(failed.wait(), 3)
                    async with Subscriber(path) as reconnect:
                        for client in (live, reconnect):
                            trace = SSETrace()
                            await read_until(client, trace, "token")
                            assert trace.message_id == "old" and trace.text == "Общий"
                        resume.set()
                        assert (await task)["status"] == "completed"
                        for client in (live, reconnect):
                            start = await client.read("message_start")
                            assert start["message_id"] not in ("old", "retry")
                            assert start["kind"] == "qa"
                            assert (
                                await client.read("token")
                                == TokenEvent(
                                    message_id=start["message_id"], delta=saved
                                ).model_dump()
                            )
                            await client.read("done", "0:0:1:3")
                finally:
                    resume.set()
                    await task

    asyncio.run(scenario())


@pytest.mark.parametrize("lose_tail", [False, True])
def test_confirmed_retry_keeps_identity_and_only_sends_missing_tail(
    migrated_database, redis_dsn, monkeypatch, lose_tail
):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (
            dao,
            run,
            sessions,
            redis,
        ):
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            original = redis.eval
            release = asyncio.Event()

            async def publish(*args):
                if lose_tail and json.loads(args[-2]).get("delta") == " ответ":
                    raise RedisConnectionError("synthetic")
                return await original(*args)

            async def turn(*args, on_event, **kwargs):
                for message_id in ("old", "retry"):
                    await on_event(MessageStartEvent(message_id=message_id, kind="qa"))
                    await on_event(TokenEvent(message_id=message_id, delta="Общий"))
                await release.wait()
                await on_event(TokenEvent(message_id="retry", delta=" ответ"))
                return Turn(reply="Общий ответ", question=None)

            monkeypatch.setattr(redis, "eval", publish)
            monkeypatch.setattr("edu_doc_agent.worker.graph_adapter.run_turn", turn)
            adapter = graph_adapter(None, dao, sessions, None, redis)
            async with Subscriber(path) as live:
                task = asyncio.create_task(
                    SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                )
                try:
                    trace = SSETrace()
                    while trace.message_id != "retry":
                        await read_until(live, trace, "token")
                    assert trace.text == "Общий"
                    release.set()
                    assert await live.read("token", None if lose_tail else "0:0:1:5") == (
                        TokenEvent(message_id="retry", delta=" ответ").model_dump()
                    )
                    await live.read("done", "0:0:1:5" if lose_tail else "0:0:1:6")
                finally:
                    release.set()
                    await task

    asyncio.run(scenario())


def test_waiting_and_visibility_cleanup(migrated_database, redis_dsn, monkeypatch):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (dao, run, _, redis):
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            channel = run_events_channel(run.id)
            assert await dao.claim_run_for_execution(run.id) == 0
            async with Subscriber(path) as live:
                assert await dao.mark_run_waiting_for_input(
                    run.id, pending_question={"type": "clarification", "question": "Какой?"}
                )
                paused = await dao.get_run(run.session_id, run.id)
                await publish_terminal_event(redis, paused)
                assert (await live.read("message_start"))["kind"] == "clarification"
                assert (await live.read("token"))["delta"] == "Какой?"
                await live.read("waiting_for_input", "0:0:1:1")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get(path)
                assert response.text.count("event: ") == 1
                assert "event: waiting_for_input" in response.text
                assert (await client.get(path.replace("synthetic", "wrong"))).status_code == 404
                assert (await client.post(path.replace("/events", "/cancel"))).status_code == 200
                assert (await snapshot(redis, run.id)).terminal.type == "cancelled"
                await dao.delete_session(run.session_id)
                assert (await client.get(path)).status_code == 404
                assert (await redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


def test_pool_acquisition_timeout_releases_heartbeat_and_cancel(
    migrated_database, redis_dsn, monkeypatch
):
    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (dao, run, _, _redis):
            pool = BlockingConnectionPool.from_url(redis_dsn, max_connections=1, timeout=None)
            async with Redis.from_pool(pool) as limited, limited.client() as occupied:
                await occupied.ping()
                pub = await claim(dao, run, limited)
                # Свободных соединений не будет до конца теста.
                await asyncio.wait_for(pub.emit(make_stage_event("qa")), 0.5)
                assert await asyncio.wait_for(
                    dao.touch_heartbeat(
                        run.id, expected_reconcile_attempts=0, expected_resume_seq=0
                    ),
                    1,
                )
                assert (
                    await asyncio.wait_for(dao.cancel_run(run.session_id, run.id), 1)
                ).cancel_requested_at
                await pub.aclose()

    asyncio.run(scenario())


def test_graph_to_sse_reporter_streams_before_eof_and_reconnect(
    migrated_database, redis_dsn, monkeypatch, tmp_path
):
    first_delta = "Проверено:"
    rest_delta = " нарушений 0."

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch, action="check") as (
            dao,
            run,
            sessions,
            redis,
        ):
            storage = LocalFileStorage(tmp_path / "storage")
            release = asyncio.Event()
            reporter = StreamingChat(
                messages=iter([]), scripts=[[first_delta, release, rest_delta]]
            )
            models = Models()
            models.by_role["reporter"] = reporter
            messages = MessageDAO(sessions)
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            channel = run_events_channel(run.id)

            async with graph_runtime(migrated_database, models, storage=storage) as graph:
                adapter = graph_adapter(graph, dao, sessions, storage, redis)
                async with Subscriber(path) as live:
                    runner_task = asyncio.create_task(
                        SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                    )
                    try:
                        live_trace = SSETrace()
                        _, first, first_id = await read_until(live, live_trace, "token")
                        assert first["delta"] == first_delta and first_id is not None
                        assert not runner_task.done() and not release.is_set()
                        assert live_trace.text == first_delta

                        # Переподключение во время генерации получает снимок как замену, без дублей.
                        async with Subscriber(path) as second:
                            snap_trace = SSETrace()
                            _, replay, replay_id = await read_until(second, snap_trace, "token")
                            assert replay["delta"] == first_delta and replay_id is not None
                            assert snap_trace.text == live_trace.text
                            assert snap_trace.starts == live_trace.starts

                            release.set()
                            assert (await read_terminal(live, live_trace))[0] == "done"
                            assert (await read_terminal(second, snap_trace))[0] == "done"
                            assert live_trace.text == snap_trace.text
                            assert live_trace.text.startswith(
                                first_delta + rest_delta + "\n\nПроверка завершена."
                            )
                            assert len(live_trace.starts) == len(snap_trace.starts) == 1
                            await asyncio.wait_for(live.task, 2)
                            await asyncio.wait_for(second.task, 2)

                        result = await asyncio.wait_for(runner_task, 5)
                    finally:
                        release.set()
                        if not runner_task.done():
                            runner_task.cancel()
                            await asyncio.gather(runner_task, return_exceptions=True)

                assert result["status"] == "completed"
                stored = await dao.get_run(run.session_id, run.id)
                assert stored.status == "completed"
                persisted = await messages.get_message_content(
                    session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                )
                assert persisted == live_trace.text
                deltas = [data["delta"] for event, data, _ in live_trace.events if event == "token"]
                assert deltas[0] == first_delta
                assert len(reporter.streams) == 1
                assert not reporter.calls
                assert (await snapshot(redis, run.id)).reply_buffer == persisted
                assert (await redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


def test_graph_to_sse_qa_ready_block_with_numeric_citation_without_public_call(
    migrated_database, redis_dsn, monkeypatch, tmp_path
):
    answer = "См. ФГОС, п. 2.1. Объём — 20 з.е., раздел 3, 2026 год."
    accepted = call("QAAnswer", answer=answer)
    accepted.tool_calls[0]["id"] = "2"

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (
            dao,
            run,
            sessions,
            redis,
        ):
            storage = LocalFileStorage(tmp_path / "storage")
            chat = StreamingChat(messages=iter([accepted]), scripts=[])
            models = Models()
            models.by_role["qa"] = chat
            messages = MessageDAO(sessions)
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"

            async with graph_runtime(migrated_database, models, storage=storage) as graph:
                adapter = graph_adapter(graph, dao, sessions, storage, redis)
                async with Subscriber(path) as live:
                    runner_task = asyncio.create_task(
                        SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                    )
                    try:
                        trace = SSETrace()
                        _, start, _ = await read_until(live, trace, "message_start")
                        assert start["kind"] == "qa"
                        terminal, _, _ = await read_terminal(live, trace)
                        assert terminal == "done"
                        await asyncio.wait_for(live.task, 2)
                        result = await asyncio.wait_for(runner_task, 5)
                    finally:
                        if not runner_task.done():
                            runner_task.cancel()
                            await asyncio.gather(runner_task, return_exceptions=True)

                assert result["status"] == "completed"
                persisted = await messages.get_message_content(
                    session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                )
                assert persisted == trace.text == answer
                assert len(trace.starts) == 1
                deltas = [data["delta"] for event, data, _ in trace.events if event == "token"]
                assert deltas == [answer]
                assert len(chat.calls) == 1
                assert not chat.streams
                assert (await snapshot(redis, run.id)).reply_buffer == answer

    asyncio.run(scenario())


def test_graph_to_sse_clarification_ready_block_without_public_call(
    migrated_database, redis_dsn, monkeypatch, tmp_path
):
    question = "Какой код направления?"
    accepted = decision(kind="unclear", question=question, about="direction_code")

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch, action=None) as (
            dao,
            run,
            sessions,
            redis,
        ):
            storage = LocalFileStorage(tmp_path / "storage")
            chat = StreamingChat(messages=iter([accepted]), scripts=[])
            models = Models()
            models.by_role["orchestrator"] = chat
            messages = MessageDAO(sessions)
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            channel = run_events_channel(run.id)

            async with graph_runtime(migrated_database, models, storage=storage) as graph:
                adapter = graph_adapter(graph, dao, sessions, storage, redis)
                async with Subscriber(path) as live:
                    runner_task = asyncio.create_task(
                        SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                    )
                    try:
                        trace = SSETrace()
                        _, start, _ = await read_until(live, trace, "message_start")
                        assert start["kind"] == "clarification"
                        terminal, _, _ = await read_terminal(live, trace)
                        assert terminal == "waiting_for_input"
                        await asyncio.wait_for(live.task, 2)
                        result = await asyncio.wait_for(runner_task, 5)
                    finally:
                        if not runner_task.done():
                            runner_task.cancel()
                            await asyncio.gather(runner_task, return_exceptions=True)

                assert result["status"] == "waiting_for_input"
                pending = (await dao.get_run(run.session_id, run.id)).pending_question
                assert pending["type"] == "clarification"
                assert pending["question"] == trace.text == question
                assert pending["options"] == ["Проверить без ФГОС"]
                persisted = await messages.get_message_content(
                    session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                )
                assert persisted == question
                deltas = [data["delta"] for event, data, _ in trace.events if event == "token"]
                assert deltas == [question]
                assert len(chat.calls) == 1 and not chat.streams
                assert (await snapshot(redis, run.id)).reply_buffer == question
                assert (await redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


def test_graph_to_sse_ready_pending_confirmation_and_explanation(
    migrated_database, redis_dsn, monkeypatch, tmp_path
):
    question_text = "Укажите новый объём?"
    comment = "Нужно уточнить объём."
    draft = "Текст для документа."
    explanation = "В таблице трудоёмкости указано 4 з.е."
    expected_missing = f"{comment}\n\n{question_text}\n\n«{draft}»"

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch, action="generate") as (
            dao,
            run,
            sessions,
            redis,
        ):
            storage = LocalFileStorage(tmp_path / "storage")
            documents = DocumentDAO(sessions)
            messages = MessageDAO(sessions)
            doc_id = uuid4()
            await documents.create_document(
                session_id=run.session_id,
                doc_id=doc_id,
                filename="a.md",
                content_type="text/markdown",
                size_bytes=4,
                storage_key="a.md",
            )
            chat = StreamingChat(
                messages=iter(
                    [
                        ask(question_text, ["6 з.е."], comment=comment, draft=draft),
                        call(
                            "propose_change",
                            edits=[{"course_id": str(doc_id), "path": "credits", "value": 4}],
                            rationale="Таблица подтверждает 4 з.е.",
                        ),
                        call("explain_draft", answer=explanation),
                    ]
                ),
                scripts=[],
            )
            models = Models()
            models.by_role["generator"] = chat
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            ingestor = Ingestor({"a.md": ("rpd", rpd(title="Физика", credits=6))})

            async with graph_runtime(
                migrated_database, models, ingestor=ingestor, storage=storage
            ) as graph:
                runner = SessionRunner(dao, redis=redis)
                adapter = graph_adapter(graph, dao, sessions, storage, redis)
                async with Subscriber(path) as live:
                    first_task = asyncio.create_task(
                        runner.execute(run.session_id, run.id, adapter)
                    )
                    try:
                        first_trace = SSETrace()
                        _, start, _ = await read_until(live, first_trace, "message_start")
                        assert start["kind"] == "missing_data"
                        terminal, _, _ = await read_terminal(live, first_trace)
                        assert terminal == "waiting_for_input"
                        await asyncio.wait_for(live.task, 2)
                        result = await asyncio.wait_for(first_task, 5)
                    finally:
                        if not first_task.done():
                            first_task.cancel()
                            await asyncio.gather(first_task, return_exceptions=True)

                assert result["status"] == "waiting_for_input"
                paused = await dao.get_run(run.session_id, run.id)
                pending = paused.pending_question
                assert pending["type"] == "missing_data"
                assert pending["question"] == first_trace.text == expected_missing
                assert pending["options"] == ["Принять текст", "6 з.е."]
                assert (
                    await messages.get_message_content(
                        session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                    )
                    == expected_missing
                )
                assert [
                    data["delta"] for event, data, _ in first_trace.events if event == "token"
                ] == [expected_missing]

                resumed = await dao.resume_waiting_run(
                    run.session_id,
                    run.id,
                    question_id=UUID(paused.pending_question_with_id["question_id"]),
                    answer="Принять текст",
                )
                assert resumed is not None and resumed.run.resume_seq == 1

                async with Subscriber(path) as live_again:
                    second_task = asyncio.create_task(
                        runner.execute(
                            run.session_id,
                            run.id,
                            adapter,
                            is_resume=True,
                            resume_seq=resumed.run.resume_seq,
                        )
                    )
                    try:
                        second_trace = SSETrace()
                        _, start, _ = await read_until(live_again, second_trace, "message_start")
                        assert start["kind"] == "confirmation"
                        terminal, _, _ = await read_terminal(live_again, second_trace)
                        assert terminal == "waiting_for_input"
                        await asyncio.wait_for(live_again.task, 2)
                        result = await asyncio.wait_for(second_task, 5)
                    finally:
                        if not second_task.done():
                            second_task.cancel()
                            await asyncio.gather(second_task, return_exceptions=True)

                assert result["status"] == "waiting_for_input"
                confirmation = (await dao.get_run(run.session_id, run.id)).pending_question
                assert confirmation["type"] == "confirmation"
                assert confirmation["question"] == second_trace.text
                assert confirmation["options"] == ["Применить", "Отклонить"]
                assert confirmation["change_id"]
                assert confirmation["question"].startswith("Предлагаемое изменение:")
                assert "было «6», стало «4»" in confirmation["question"]
                assert confirmation["question"].count("Предлагаемое изменение:") == 1
                assert confirmation["question"].count("Применить изменение?") == 1
                assert (
                    await messages.get_message_content(
                        session_id=run.session_id, run_id=run.id, role="assistant", sequence=1
                    )
                    == second_trace.text
                )
                assert [
                    data["delta"] for event, data, _ in second_trace.events if event == "token"
                ] == [confirmation["question"]]

                paused_again = await dao.get_run(run.session_id, run.id)
                resumed_explanation = await dao.resume_waiting_run(
                    run.session_id,
                    run.id,
                    question_id=UUID(paused_again.pending_question_with_id["question_id"]),
                    answer="Почему?",
                )
                assert resumed_explanation is not None
                assert resumed_explanation.run.resume_seq == 2

                async with Subscriber(path) as live_explained:
                    third_task = asyncio.create_task(
                        runner.execute(
                            run.session_id,
                            run.id,
                            adapter,
                            is_resume=True,
                            resume_seq=resumed_explanation.run.resume_seq,
                        )
                    )
                    try:
                        third_trace = SSETrace()
                        _, start, _ = await read_until(live_explained, third_trace, "message_start")
                        assert start["kind"] == "confirmation"
                        terminal, _, _ = await read_terminal(live_explained, third_trace)
                        assert terminal == "waiting_for_input"
                        await asyncio.wait_for(live_explained.task, 2)
                        result = await asyncio.wait_for(third_task, 5)
                    finally:
                        if not third_task.done():
                            third_task.cancel()
                            await asyncio.gather(third_task, return_exceptions=True)

                assert result["status"] == "waiting_for_input"
                explained = (await dao.get_run(run.session_id, run.id)).pending_question
                expected_explained = explanation + "\n\n" + confirmation["question"]
                assert explained["type"] == "confirmation"
                assert explained["question"] == third_trace.text == expected_explained
                assert explained["options"] == confirmation["options"]
                assert explained["change_id"] == confirmation["change_id"]
                assert (
                    await messages.get_message_content(
                        session_id=run.session_id, run_id=run.id, role="assistant", sequence=2
                    )
                    == expected_explained
                )
                assert [
                    data["delta"] for event, data, _ in third_trace.events if event == "token"
                ] == [expected_explained]
                assert len(chat.calls) == 3 and not chat.streams

    asyncio.run(scenario())


def test_graph_to_sse_rejected_service_content_never_reaches_commit_or_sse(
    migrated_database, redis_dsn, monkeypatch, tmp_path
):
    claim_text = "Объём программы — 20 з.е."
    rejected_reasoning = f"{claim_text} <think>черновик</think>"
    rejected_array = f'{claim_text} ["assistant", "tool_call", "internal-test"]'

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (
            dao,
            run,
            sessions,
            redis,
        ):
            storage = LocalFileStorage(tmp_path / "storage")
            chat = StreamingChat(
                messages=iter(
                    [
                        call("QAAnswer", answer=rejected_reasoning),
                        call("QAAnswer", answer=rejected_array),
                        call("QAAnswer", answer=claim_text),
                    ]
                ),
                scripts=[],
            )
            models = Models()
            models.by_role["qa"] = chat
            messages = MessageDAO(sessions)
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            channel = run_events_channel(run.id)

            async with graph_runtime(migrated_database, models, storage=storage) as graph:
                adapter = graph_adapter(graph, dao, sessions, storage, redis)
                async with Subscriber(path) as live:
                    runner_task = asyncio.create_task(
                        SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                    )
                    try:
                        trace = SSETrace()
                        _, start, _ = await read_until(live, trace, "message_start")
                        assert start["kind"] == "qa"
                        terminal, _, _ = await read_terminal(live, trace)
                        assert terminal == "done"
                        await asyncio.wait_for(live.task, 2)
                        result = await asyncio.wait_for(runner_task, 5)
                    finally:
                        if not runner_task.done():
                            runner_task.cancel()
                            await asyncio.gather(runner_task, return_exceptions=True)

                assert result["status"] == "completed"
                persisted = await messages.get_message_content(
                    session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                )
                assert persisted == trace.text == claim_text
                assert len(trace.starts) == 1
                deltas = [data["delta"] for event, data, _ in trace.events if event == "token"]
                assert deltas == [claim_text]
                assert len(chat.calls) == 3 and not chat.streams
                assert "служебный формат" in str(chat.calls[1][-1].content)
                assert "служебный формат" in str(chat.calls[2][-1].content)
                wire = json.dumps(trace.events, ensure_ascii=False).lower()
                for leaked in ("черновик", "think", "internal-test", "tool_call"):
                    assert leaked not in wire and leaked not in persisted.lower()
                state = await snapshot(redis, run.id)
                assert state.reply_buffer == claim_text
                assert (await redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


def test_graph_to_sse_rejected_identifier_and_service_content_never_reach_pending_question(
    migrated_database, redis_dsn, monkeypatch, tmp_path
):
    question_text = "Укажите новый объём?"
    bad_comment = "Нужно уточнить объём. <reasoning>черновик</reasoning>"
    clean_comment = "Нужно уточнить объём."
    clean_draft = "Текст для документа."

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch, action="generate") as (
            dao,
            run,
            sessions,
            redis,
        ):
            storage = LocalFileStorage(tmp_path / "storage")
            documents = DocumentDAO(sessions)
            messages = MessageDAO(sessions)
            doc_id = uuid4()
            await documents.create_document(
                session_id=run.session_id,
                doc_id=doc_id,
                filename="a.md",
                content_type="text/markdown",
                size_bytes=4,
                storage_key="a.md",
            )
            chat = StreamingChat(
                messages=iter(
                    [
                        ask(
                            question_text,
                            ["6 з.е."],
                            comment="Уточнение.",
                            draft=f"Текст для документа {doc_id}.",
                        ),
                        ask(question_text, ["6 з.е."], comment=bad_comment),
                        ask(
                            question_text,
                            ["6 з.е."],
                            comment=clean_comment,
                            draft=clean_draft,
                        ),
                    ]
                ),
                scripts=[],
            )
            models = Models()
            models.by_role["generator"] = chat
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            channel = run_events_channel(run.id)
            ingestor = Ingestor({"a.md": ("rpd", rpd(title="Физика", credits=6))})

            async with graph_runtime(
                migrated_database, models, ingestor=ingestor, storage=storage
            ) as graph:
                adapter = graph_adapter(graph, dao, sessions, storage, redis)
                async with Subscriber(path) as live:
                    runner_task = asyncio.create_task(
                        SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                    )
                    try:
                        trace = SSETrace()
                        _, start, _ = await read_until(live, trace, "message_start")
                        assert start["kind"] == "missing_data"
                        terminal, _, _ = await read_terminal(live, trace)
                        assert terminal == "waiting_for_input"
                        await asyncio.wait_for(live.task, 2)
                        result = await asyncio.wait_for(runner_task, 5)
                    finally:
                        if not runner_task.done():
                            runner_task.cancel()
                            await asyncio.gather(runner_task, return_exceptions=True)

                assert result["status"] == "waiting_for_input"
                pending = (await dao.get_run(run.session_id, run.id)).pending_question
                expected = f"{clean_comment}\n\n{question_text}\n\n«{clean_draft}»"
                assert pending["type"] == "missing_data"
                assert pending["question"] == trace.text == expected
                assert pending["options"] == ["Принять текст", "6 з.е."]
                persisted = await messages.get_message_content(
                    session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                )
                assert persisted == expected
                deltas = [data["delta"] for event, data, _ in trace.events if event == "token"]
                assert deltas == [expected]
                wire = json.dumps(trace.events, ensure_ascii=False).lower()
                pending_wire = json.dumps(pending, ensure_ascii=False).lower()
                for leaked in ("черновик", "think", "reasoning", str(doc_id)):
                    assert leaked.lower() not in wire
                    assert leaked.lower() not in pending_wire
                assert len(chat.calls) == 3 and not chat.streams
                assert "служебные имена" in str(chat.calls[1][-1].content)
                assert str(doc_id) in str(chat.calls[1][-1].content)
                assert "служебный формат" in str(chat.calls[2][-1].content)
                state = await snapshot(redis, run.id)
                assert state.reply_buffer == expected
                assert (await redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


def test_live_sse_follows_same_generation_attempt_replacement(
    migrated_database, redis_dsn, monkeypatch
):
    monkeypatch.setattr(sse, "RECONCILE_INTERVAL_SECONDS", 0.05)

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch) as (dao, run, _, redis):
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            channel = run_events_channel(run.id)
            old = await claim(dao, run, redis)
            async with Subscriber(path) as live:
                trace = SSETrace()
                await old.emit(MessageStartEvent(message_id="old", kind="qa"))
                await old.emit(TokenEvent(message_id="old", delta="старый"))
                await read_until(live, trace, "token")
                assert trace.text == "старый"

                assert await dao.requeue_running_run(run.id)
                new = await claim(dao, run, redis)
                assert (await dao.get_run(run.session_id, run.id)).stream_attempt == 2

                while True:
                    event, data, event_id = await next_sse(live)
                    trace.add(event, data, event_id)
                    if event == "stage" and event_id == "0:0:2:0":
                        assert data["stage"] == "queued"
                        break

                with pytest.raises(asyncio.CancelledError):
                    await old.emit(make_stage_event("report"))
                await old.aclose()
                await new.emit(MessageStartEvent(message_id="new", kind="qa"))
                await new.emit(TokenEvent(message_id="new", delta="новый"))
                await read_until(live, trace, "message_start")
                await read_until(live, trace, "token")
                assert trace.text == "новый"
                assert [start["message_id"] for start in trace.starts] == ["old", "new"]

                await new.aclose()
                assert await dao.mark_run_completed(run.id, reply="новый")
                completed = await dao.get_run(run.session_id, run.id)
                await publish_terminal_event(redis, completed)
                terminal, _, terminal_id = await read_terminal(live, trace)
                assert terminal == "done" and terminal_id == "0:0:2:3"
                assert trace.text == "новый"
                await asyncio.wait_for(live.task, 2)

            state = await snapshot(redis, run.id)
            assert state.attempt == 2 and state.last_seq == 3
            assert state.reply_buffer == "новый" and state.terminal.type == "done"
            assert (await redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


def test_graph_to_sse_cancellation_during_reporter_generation(
    migrated_database, redis_dsn, monkeypatch, tmp_path
):
    first_delta = "Первый итог"

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch, action="check") as (
            dao,
            run,
            sessions,
            redis,
        ):
            storage = LocalFileStorage(tmp_path / "storage")
            release = asyncio.Event()
            reporter = StreamingChat(
                messages=iter([]), scripts=[[first_delta, release, " проверки."]]
            )
            models = Models()
            models.by_role["reporter"] = reporter
            messages = MessageDAO(sessions)
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            channel = run_events_channel(run.id)

            async with graph_runtime(migrated_database, models, storage=storage) as graph:
                adapter = graph_adapter(graph, dao, sessions, storage, redis)
                async with Subscriber(path) as live:
                    runner_task = asyncio.create_task(
                        SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                    )
                    try:
                        trace = SSETrace()
                        await read_until(live, trace, "token")
                        assert trace.text == first_delta and not runner_task.done()

                        cancelled = await dao.cancel_run(run.session_id, run.id)
                        assert cancelled is not None
                        assert cancelled.status == "running"
                        assert cancelled.cancel_requested_at is not None

                        terminal, _, _ = await read_terminal(live, trace)
                        assert terminal == "cancelled"
                        result = await asyncio.wait_for(runner_task, 5)
                        assert result["status"] == "cancelled"
                        assert trace.text == first_delta
                        assert len(trace.starts) == 1
                        assert not release.is_set()
                        await asyncio.wait_for(live.task, 2)
                    finally:
                        release.set()
                        if not runner_task.done():
                            runner_task.cancel()
                            await asyncio.gather(runner_task, return_exceptions=True)

                assert len(reporter.streams) == 1 and not reporter.calls
                assert (
                    await messages.get_message_content(
                        session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                    )
                    is None
                )
                state = await snapshot(redis, run.id)
                assert state.terminal.type == "cancelled"
                assert (await redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


def test_redis_publish_failure_does_not_stop_graph_and_sse_repairs_from_db(
    migrated_database, redis_dsn, monkeypatch, tmp_path
):
    monkeypatch.setattr(sse, "RECONCILE_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr("edu_doc_agent.orchestration.structured.RETRY_DELAY", 0)
    first_delta = "Краткий итог"
    summary = first_delta + " проверки приведён ниже."

    async def scenario():
        async with transport(migrated_database, redis_dsn, monkeypatch, action="check") as (
            dao,
            run,
            sessions,
            redis,
        ):
            storage = LocalFileStorage(tmp_path / "storage")
            release = asyncio.Event()
            chat = StreamingChat(
                messages=iter([]),
                scripts=[[first_delta, release, ConnectionError("synthetic")], [summary]],
            )
            models = Models()
            models.by_role["reporter"] = chat
            messages = MessageDAO(sessions)
            path = f"/api/v1/sessions/{run.session_id}/runs/{run.id}/events"
            channel = run_events_channel(run.id)
            original_eval = redis.eval
            fail_publish = False
            lost = []

            async def eval_or_fail(*args):
                if fail_publish:
                    lost.append(json.loads(args[-2]))
                    raise RedisConnectionError("synthetic-private")
                return await original_eval(*args)

            monkeypatch.setattr(redis, "eval", eval_or_fail)
            async with Redis.from_url(redis_dsn) as subscriber_redis:
                monkeypatch.setitem(
                    app.dependency_overrides, get_pubsub_redis, lambda: subscriber_redis
                )
                async with graph_runtime(migrated_database, models, storage=storage) as graph:
                    adapter = graph_adapter(graph, dao, sessions, storage, redis)
                    async with Subscriber(path) as live:
                        runner_task = asyncio.create_task(
                            SessionRunner(dao, redis=redis).execute(run.session_id, run.id, adapter)
                        )
                        try:
                            trace = SSETrace()
                            await read_until(live, trace, "token")
                            assert trace.text == first_delta and not runner_task.done()

                            fail_publish = True
                            release.set()
                            terminal, _, _ = await read_terminal(live, trace)
                            assert terminal == "done"
                            result = await asyncio.wait_for(runner_task, 5)
                            assert result["status"] == "completed"
                            assert len(chat.streams) == 2
                            assert [event["type"] for event in lost] == ["message_start", "done"]
                            assert trace.text.startswith(summary + "\n\nПроверка завершена.")
                            assert len(trace.starts) == 2
                            assert trace.starts[1]["message_id"] not in (
                                trace.starts[0]["message_id"],
                                lost[0]["message_id"],
                            )
                            assert trace.events[-2][1]["delta"] == trace.text
                            await asyncio.wait_for(live.task, 2)
                        finally:
                            release.set()
                            if not runner_task.done():
                                runner_task.cancel()
                                await asyncio.gather(runner_task, return_exceptions=True)

                    persisted = await messages.get_message_content(
                        session_id=run.session_id, run_id=run.id, role="assistant", sequence=0
                    )
                    assert persisted == trace.text
                    state = await snapshot(redis, run.id)
                    assert state.reply_buffer == first_delta
                    assert state.terminal is None
                    assert (await subscriber_redis.pubsub_numsub(channel))[0][1] == 0

    asyncio.run(scenario())


def test_stream_attempt_migration_preserves_existing_runs(database):
    database.migrate("62a0cc52b5cd")
    identifier = uuid4()
    with database.engine.begin() as db:
        db.execute(text("INSERT INTO sessions (id, status) VALUES ('legacy', 'active')"))
        db.execute(
            text("INSERT INTO runs (id, session_id, status) VALUES (:id, 'legacy', 'queued')"),
            {"id": identifier},
        )
    database.migrate()
    with database.engine.connect() as db:
        assert (
            db.scalar(text("SELECT stream_attempt FROM runs WHERE id=:id"), {"id": identifier}) == 0
        )
    result = database.alembic("downgrade", "62a0cc52b5cd")
    assert result.returncode == 0, result.stderr
    with database.engine.connect() as db:
        assert (
            db.scalar(text("SELECT status FROM runs WHERE id=:id"), {"id": identifier}) == "queued"
        )
