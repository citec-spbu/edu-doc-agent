"""Synthetic SSE transport and reader lifecycle, without a browser or Redis."""

import asyncio
from threading import Event, Thread
from unittest.mock import Mock

import httpx
import pytest

from edu_doc_agent.api.sse import _Cursor, format_sse
from edu_doc_agent.events import (
    MessageStartEvent,
    RunStreamState,
    TokenEvent,
    make_stage_event,
    make_terminal_event,
)
from ui import progress
from ui.api_client import APIClient, APIError
from ui.progress import follow


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.fixture
def stream(monkeypatch):
    client = httpx.AsyncClient
    handler = Mock()
    clients = []

    def factory(**kwargs):
        instance = client(transport=httpx.MockTransport(handler), **kwargs)
        clients.append(instance)
        return instance

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setenv("API_URL", "http://api:8000/")
    yield handler
    assert all(instance.is_closed for instance in clients)


def response(chunks):
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=chunks)


async def collect():
    return [event async for event in APIClient().run_events("s /", "a?")]


@pytest.mark.parametrize("terminal", ["done", "waiting_for_input", "failed", "cancelled"])
def test_wire_multiline_and_snapshot_watermark(stream, terminal):
    stage = make_stage_event("check_llm", current=0, total=24)
    end = make_terminal_event(terminal)
    raw = (
        "\ufeff: ping\r\n\r\n"
        'event: stage\r\ndata: {"type":"stage","stage":"check_llm",\r\n'
        f'data: "label":"{stage.label}", "current":0, "total":24}}\r\n\r\n'
        'event: message_start\ndata: {"type":"message_start","message_id":"m","kind":"qa"}\n\n'
        'id: 0:1:2:8\nevent: token\ndata: {"type":"token","message_id":"m","delta":"ответ"}\n\n'
        'id: 0:1:2:7\nevent: stage\ndata: {"type":"stage","stage":"qa","label":"старый"}\n\n'
        f"id: 0:1:2:9\revent: {terminal}\rdata: {end.model_dump_json()}\r\r"
    ).encode()
    chunks = Chunks(*(raw[i : i + 1] for i in range(len(raw))), AssertionError("past terminal"))
    stream.return_value = response(chunks)
    assert asyncio.run(collect()) == [stage, end]
    assert chunks.closed
    request = stream.call_args.args[0]
    assert str(request.url) == "http://api:8000/api/v1/sessions/s%20%2F/runs/a%3F/events"
    assert request.method == "GET" and request.headers["accept"] == "text/event-stream"
    assert request.extensions["timeout"]["connect"] == 3
    assert 15 < request.extensions["timeout"]["read"] <= 30


def test_malformed_frames_do_not_hide_later_stages(stream):
    stage = make_stage_event("review")
    valid = stage.model_dump_json().encode()
    stream.return_value = response(
        Chunks(
            b": ping\n\nevent: stage\ndata: \xff\n\nevent: stage\ndata: {\n\n",
            b'event: other\ndata: {"type":"other"}\n\nevent: stage\ndata: {"type":"done"}\n\n',
            b'event: stage\ndata: {"type":"stage","stage":"review","label":"x","total":0}\n\n',
            b'event: stage\ndata: {"type":"stage","stage":"qa","label":"x","current":false}\n\n',
            b"id: 0:x:1\nevent: stage\ndata: " + valid + b"\n\n",
            b"event: token\ndata: " + b"x" * 100000 + b"\n\n",
            b"event: stage\ndata: " + valid + b'\n\nevent: done\ndata: {"type":"done"}\n',
        )
    )
    assert asyncio.run(collect()) == [stage]


def test_replacement_execution_and_snapshot_without_stage(stream):
    first = make_stage_event("check_llm", current=7, total=24)
    second = make_stage_event("ingest")
    token = 'event: token\ndata: {"type":"token","message_id":"m","delta":"ответ"}\n\n'
    stream.return_value = response(
        Chunks(
            (
                f"id: 0:0:1:12\nevent: stage\ndata: {first.model_dump_json()}\n\n"
                f"event: stage\ndata: {second.model_dump_json()}\n\nid: 0:0:2:2\n{token}"
                f"id: 0:0:1:13\nevent: stage\ndata: {first.model_dump_json()}\n\n"
                f"id: 1:0:1:1\n{token}"
            ).encode()
        )
    )
    assert asyncio.run(collect()) == [first, second, None]


def test_production_snapshot_replacement_and_terminal_frames(stream):
    stage = make_stage_event("check_llm", current=0, total=24)
    start = MessageStartEvent(message_id="attempt-1", kind="qa")
    token = TokenEvent(message_id="attempt-1", delta="Готовый ответ")
    done = make_terminal_event("done")
    snapshot = RunStreamState(
        run_id="run-1",
        resume_seq=0,
        generation=1,
        attempt=2,
        last_seq=8,
        stage=stage,
        message_start=start,
        reply_buffer=token.delta,
    )
    snapshot_frames = _Cursor((0, 1, 2), 0).replay(snapshot)
    assert len(snapshot_frames) == 3
    assert not snapshot_frames[0].startswith("id:")
    assert snapshot_frames[-1].startswith("id: 0:1:2:8\n")

    stale = format_sse(make_stage_event("ingest"), (0, 1, 2), 7)
    replacement = RunStreamState(
        run_id="run-1",
        resume_seq=0,
        generation=2,
        attempt=0,
        last_seq=4,
        message_start=MessageStartEvent(message_id="attempt-2", kind="qa"),
        reply_buffer="Новый ответ",
    )
    replacement_frames = _Cursor((0, 2, 0), 0).replay(replacement)
    report = make_stage_event("report")
    raw = (
        "".join(snapshot_frames)
        + ": ping\n\n"
        + stale
        + "".join(replacement_frames)
        + format_sse(report, (0, 2, 0), 5)
        + format_sse(done, (0, 2, 0), 6)
    ).encode()
    stream.return_value = response(Chunks(raw))

    assert asyncio.run(collect()) == [stage, None, report, done]


def test_disconnect_reconnect_and_terminal_cleanup(stream, monkeypatch):
    first = make_stage_event("ingest")
    second = make_stage_event("report")
    broken = Chunks(
        f"id: 0:0:1:1\nevent: stage\ndata: {first.model_dump_json()}\n\n".encode(),
        httpx.ReadError("disconnected"),
    )
    observed = Event()
    finish = asyncio.Event()

    class Replay(Chunks):
        async def __aiter__(self):
            yield f"id: 0:0:1:1\nevent: stage\ndata: {second.model_dump_json()}\n\n".encode()
            loop.append(asyncio.get_running_loop())
            observed.set()
            await finish.wait()
            yield b'id: 0:0:1:2\nevent: done\ndata: {"type":"done"}\n\n'

    loop = []
    delays = []

    async def backoff(delay):
        delays.append(delay)

    monkeypatch.setattr(progress.asyncio, "sleep", backoff)
    replay = Replay()
    stream.side_effect = [response(broken), response(replay)]
    api = APIClient()
    key = ("s", "r")
    reader = follow(None, api, key)
    reader.start()
    try:
        assert observed.wait(3)
        assert broken.closed and delays == [0.5]
        assert reader.poll() == (second, False)
        assert follow(reader, api, key) is reader
        loop[0].call_soon_threadsafe(finish.set)
        reader._thread.join(3)
        assert not reader._thread.is_alive()
        assert replay.closed and stream.call_count == 2
        assert reader.poll() == (None, True)
        assert reader.closed
        assert reader.poll() == (None, False)
    finally:
        reader.close()


@pytest.mark.parametrize("status", [400, 404, 410])
def test_permanent_errors_do_not_restart_on_reruns(stream, status):
    stream.return_value = httpx.Response(status, text="private details")
    api = APIClient()
    reader = follow(None, api, ("s", "r"))
    reader.start()
    reader._thread.join(3)
    assert not reader._thread.is_alive()
    assert reader.poll() == (None, False)
    assert follow(reader, api, reader.key) is reader
    reader.start()
    stream.assert_called_once()


@pytest.mark.parametrize("idle", [True, False])
def test_idle_expiry_or_switch_interrupts_blocked_read(monkeypatch, idle):
    started = Event()
    stopped = Event()
    api = APIClient()

    async def events(session_id, run_id):
        if session_id == "other":
            raise APIError("missing", 404)
        try:
            yield make_stage_event("report")
            started.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(api, "run_events", events)
    if idle:
        monkeypatch.setattr(progress, "IDLE_SECONDS", 0)
    reader = follow(None, api, ("s", "r"))
    reader.start()
    assert started.wait(3)
    if not idle:
        replacement = follow(reader, api, ("other", "r"))
        replacement.start()
        assert replacement.poll() == (None, False)
        assert follow(replacement, api, None) is None
    assert stopped.wait(3)
    reader._thread.join(3)
    assert reader.closed and not reader._thread.is_alive()


def test_close_does_not_wait_for_blocked_cleanup(monkeypatch):
    started = Event()
    cleanup_started = Event()
    release = Event()
    stage = make_stage_event("report")
    api = APIClient()

    async def events(session_id, run_id):
        try:
            yield stage
            started.set()
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await asyncio.to_thread(release.wait)

    monkeypatch.setattr(api, "run_events", events)
    reader = follow(None, api, ("s", "r"))
    reader.start()
    try:
        assert started.wait(3)
        assert reader.poll() == (stage, False)
        closer = Thread(target=reader.close)
        closer.start()
        closer.join(1)
        assert not closer.is_alive()
        assert cleanup_started.wait(3)
        assert reader.closed and reader._thread.is_alive()
    finally:
        release.set()
        reader.close()
        reader._thread.join(3)
    assert not reader._thread.is_alive()
