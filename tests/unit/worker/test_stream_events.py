"""Контракт графа, немедленная отправка, пакетирование и остановка публикации."""

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from edu_doc_agent.events import (
    MessageStartEvent,
    RunEventEnvelope,
    RunStreamState,
    TokenEvent,
    make_stage_event,
    make_terminal_event,
)
from edu_doc_agent.worker.events import REDIS_PUBLISH_TIMEOUT, RunEventPublisher
from edu_doc_agent.worker.runner import SessionRunner
from tests.fakes import InMemorySessionRunDAO


def test_wire_contract() -> None:
    identity = dict(run_id=str(uuid4()), resume_seq=1, generation=2, attempt=3)
    start = MessageStartEvent(message_id="one", kind="confirmation")
    state = RunStreamState(**identity, message_start=start, reply_buffer="А")
    assert RunStreamState.model_validate_json(state.model_dump_json()) == state
    for event in (
        start,
        TokenEvent(message_id="one", delta="А"),
        make_stage_event("review"),
        make_terminal_event("failed"),
        make_terminal_event("done"),
        make_terminal_event("waiting_for_input"),
        make_terminal_event("cancelled"),
    ):
        envelope = RunEventEnvelope(**identity, seq=1, event=event)
        assert RunEventEnvelope.model_validate_json(envelope.model_dump_json()) == envelope
    for invalid in (
        {"type": "token", "delta": "text"},
        {"type": "token", "message_id": "one", "delta": ""},
        {"type": "message_start", "message_id": "one", "kind": "private"},
        {**start.model_dump(), "lease": "private"},
    ):
        with pytest.raises(ValidationError):
            RunEventEnvelope(**identity, seq=1, event=invalid)
    with pytest.raises(ValidationError):
        RunStreamState(**{**identity, "attempt": -1})


class Guard:
    def __init__(self):
        self.calls = 0
        self.allowed = True
        self.locked = False

    @asynccontextmanager
    async def guard_graph_write(self, run_id, step, generation, *, attempt):
        assert (step, generation, attempt) == (1, 2, 3)
        self.calls += 1
        self.locked = True
        try:
            yield self.allowed
        finally:
            self.locked = False


def publisher(guard, redis, **kwargs):
    return RunEventPublisher(
        redis=redis,
        dao=guard,
        run_id=uuid4(),
        resume_seq=1,
        generation=2,
        attempt=3,
        stop=asyncio.Event(),
        lease_valid=lambda: True,
        **kwargs,
    )


def test_immediate_then_batched_replacement_and_drain(redis_pool) -> None:
    async def scenario():
        guard = Guard()
        sent = []
        delivered = asyncio.Event()

        async def record(*args):
            assert guard.locked
            sent.append(args[-2])
            delivered.set()
            return len(sent)

        redis_pool.eval.side_effect = record
        pub = publisher(guard, redis_pool, flush_interval=0.01)
        start = MessageStartEvent(message_id="a", kind="qa")
        token = TokenEvent(message_id="a", delta="a")
        await pub.emit(start)
        await pub.emit(token)
        assert sent == [start.model_dump_json(), token.model_dump_json()]
        delivered.clear()
        for _ in range(5):
            await pub.check_cancel()
            await pub.emit(token)
        assert guard.calls == 2
        await asyncio.wait_for(delivered.wait(), 1)
        assert TokenEvent.model_validate_json(sent[-1]).delta == "aaaaa"
        await pub.emit(token)
        await pub.emit(start)
        await pub.emit(token)
        await pub.emit(token)
        await pub.emit(MessageStartEvent(message_id="b", kind="report"))
        await pub.emit(token)
        for delta in ("б", "в", "г"):
            await pub.emit(TokenEvent(message_id="b", delta=delta))
        await pub.flush()
        await pub.aclose()
        assert [TokenEvent.model_validate_json(e).delta for e in sent if '"token"' in e] == [
            "a",
            "aaaaa",
            "a",
            "б",
            "вг",
        ]
        assert guard.calls == len(sent) == 8

    asyncio.run(scenario())


@pytest.mark.parametrize("timeout", [False, True])
def test_uncertain_delivery_disables_progress_and_releases_guard(redis_pool, timeout, caplog):
    async def scenario():
        guard = Guard()

        async def fail(*args):
            assert guard.locked
            if timeout:
                await asyncio.Event().wait()
            raise RedisConnectionError("synthetic-private")

        redis_pool.eval.side_effect = fail
        pub = publisher(guard, redis_pool)
        assert REDIS_PUBLISH_TIMEOUT == 0.1
        await asyncio.wait_for(pub.emit(make_stage_event("ingest")), 0.5)
        assert not guard.locked
        await pub.emit(make_stage_event("qa"))
        await pub.flush()
        await pub.aclose()
        assert guard.calls == redis_pool.eval.await_count == 1
        assert "synthetic-private" not in caplog.text

    asyncio.run(scenario())


def test_cancel_during_delayed_flush_stops_owner(redis_pool):
    async def scenario():
        guard = Guard()

        async def work():
            pub = publisher(guard, redis_pool, flush_interval=0)
            try:
                await pub.emit(MessageStartEvent(message_id="a", kind="qa"))
                await pub.emit(TokenEvent(message_id="a", delta="first"))
                await pub.emit(TokenEvent(message_id="a", delta="discard"))
                guard.allowed = False
                await asyncio.Event().wait()
            finally:
                await pub.aclose()

        task = asyncio.create_task(work())
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert guard.calls == 3
        assert redis_pool.eval.await_count == 2
        assert not guard.locked

    asyncio.run(scenario())


def test_watcher_signals_children_even_without_redis(monkeypatch):
    monkeypatch.setattr("edu_doc_agent.worker.runner._CANCEL_POLL_INTERVAL", 0.001)

    async def scenario():
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("test")
        entered = asyncio.Event()

        async def work(session_id, *, stop, lease_valid):
            pub = RunEventPublisher(
                redis=None,
                dao=dao,
                run_id=run.id,
                resume_seq=0,
                generation=0,
                attempt=1,
                stop=stop,
                lease_valid=lease_valid,
            )
            entered.set()
            child = asyncio.create_task(stop.wait())
            try:
                await asyncio.Event().wait()
            finally:
                assert await child
                with pytest.raises(asyncio.CancelledError):
                    await pub.check_cancel()
                await pub.aclose()

        task = asyncio.create_task(SessionRunner(dao).execute("test", run.id, work))
        await entered.wait()
        await dao.cancel_run("test", run.id)
        assert (await task)["status"] == "cancelled"

    asyncio.run(asyncio.wait_for(scenario(), 2))


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_runner_terminal_after_commit_with_safe_error(redis_pool, outcome):
    async def scenario():
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("outcome")
        observed = []

        async def record(*args):
            observed.append((run.status, args[-4], args[-2]))
            return 1

        async def logic(session_id):
            if outcome == "failed":
                raise RuntimeError("synthetic-private")
            await dao.cancel_run(session_id, run.id)
            raise asyncio.CancelledError

        redis_pool.eval.side_effect = record
        runner = SessionRunner(dao, redis=redis_pool)
        if outcome == "failed":
            with pytest.raises(RuntimeError, match="synthetic-private"):
                await runner.execute(run.session_id, run.id, logic)
        else:
            assert (await runner.execute(run.session_id, run.id, logic))["status"] == "cancelled"
        assert observed == [(outcome, 1, make_terminal_event(outcome).model_dump_json())]

    asyncio.run(scenario())
