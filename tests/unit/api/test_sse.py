"""Проверки SSE без сетевых сервисов."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from edu_doc_agent.api import sse
from edu_doc_agent.api.dependencies import get_pubsub_redis
from edu_doc_agent.events import (
    MessageStartEvent,
    RunEventEnvelope,
    RunStreamState,
    TokenEvent,
    make_stage_event,
    make_terminal_event,
)
from edu_doc_agent.main import app
from tests.fakes import InMemorySessionRunDAO


@pytest.mark.parametrize(
    "status,event",
    [
        ("completed", "done"),
        ("waiting_for_input", "waiting_for_input"),
        ("failed", "failed"),
        ("cancelled", "cancelled"),
    ],
)
def test_already_terminal_returns_one_frame(client, dao, monkeypatch, status, event):
    monkeypatch.setitem(app.dependency_overrides, get_pubsub_redis, lambda: None)
    run = asyncio.run(dao.create_queued_run("finished"))
    run.status = status
    url = f"/api/v1/sessions/finished/runs/{run.id}/events"
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-cache"
    assert response.headers["X-Accel-Buffering"] == "no"
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text.count("event: ") == 1
    assert f"event: {event}\n" in response.text
    assert client.get(url.replace("/finished/", "/wrong/")).status_code == 404


def test_disconnect_falls_back_to_db_and_ping(monkeypatch):
    monkeypatch.setattr(sse, "RECONCILE_INTERVAL_SECONDS", 0.02)

    async def scenario():
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("offline")
        await dao.claim_run_for_execution(run.id)
        pubsub = AsyncMock()
        pubsub.get_message.side_effect = RedisConnectionError("disconnected")
        stream = sse.RunEventStream(None, str(run.id), pubsub)
        request = AsyncMock()
        request.is_disconnected.return_value = False
        frames = sse.stream_run_events(request, run, stream, dao, None, keepalive_interval=0.005)
        assert await anext(frames) == ": ping\n\n"
        pubsub.aclose.assert_awaited_once()
        await dao.mark_run_failed(run.id)
        rest = [frame async for frame in frames]
        assert "event: failed" in rest[-1]
        pubsub.aclose.assert_awaited_once()

    asyncio.run(asyncio.wait_for(scenario(), 1))


def test_constant_traffic_cannot_starve_database_reconciliation(monkeypatch):
    monkeypatch.setattr(sse, "RECONCILE_INTERVAL_SECONDS", 0.02)

    async def scenario():
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("active")
        await dao.claim_run_for_execution(run.id)
        request = AsyncMock()
        request.is_disconnected.return_value = False
        stream = sse.RunEventStream(None, str(run.id))
        seq = 0

        async def traffic(timeout):
            nonlocal seq
            seq += 1
            await asyncio.sleep(0)
            return RunEventEnvelope(
                run_id=str(run.id),
                resume_seq=0,
                generation=0,
                attempt=1,
                seq=seq,
                event=make_stage_event("report"),
            )

        monkeypatch.setattr(stream, "receive", traffic)
        reads = AsyncMock(wraps=dao.get_run)
        monkeypatch.setattr(dao, "get_run", reads)
        frames = sse.stream_run_events(request, run, stream, dao, None)
        assert "event: stage" in await anext(frames)
        await dao.mark_run_failed(run.id)
        async for frame in frames:
            last = frame
        assert "event: failed" in last
        assert seq > 1
        assert reads.await_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 1))


@pytest.mark.parametrize("saved", ["начало ответа", "начало", "другой ответ"])
@pytest.mark.parametrize("final_id", ["m", "replacement", None])
def test_terminal_history_repair(saved, final_id):
    async def scenario():
        dao = InMemorySessionRunDAO()
        run = await dao.create_queued_run("history")
        start = MessageStartEvent(message_id="m", kind="qa")
        cursor = sse._Cursor((1, 2, 3), 7, start, "начало")
        messages = AsyncMock()
        messages.get_message_content.return_value = saved
        terminal = make_terminal_event("done")
        state = RunStreamState(
            run_id=str(run.id),
            resume_seq=1,
            generation=2,
            attempt=3,
            last_seq=8,
            message_start=start,
            reply_buffer="начало",
            terminal=terminal,
        )
        frames = await cursor.finish(run, terminal, messages, state, final_message_id=final_id)
        assert frames[-1].startswith("id: 1:2:3:8\nevent: done")
        if final_id == "m" and saved.startswith("начало"):
            if saved == "начало":
                assert len(frames) == 1
                return
            assert len(frames) == 2
            message_id, tail = "m", " ответа"
        else:
            assert len(frames) == 3
            assert "event: message_start" in frames[0]
            message_id = json.loads(frames[0].split("data: ")[1])["message_id"]
            assert message_id not in ("m", "replacement")
            tail = saved
        assert TokenEvent(message_id=message_id, delta=tail).model_dump_json() in frames[-2]

    asyncio.run(scenario())
