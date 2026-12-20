"""SSE для одного запуска. Redis хранит прогресс, PostgreSQL определяет исход."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from uuid import UUID, uuid4

import anyio
from fastapi import Request
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError
from starlette.types import Receive, Scope, Send

from edu_doc_agent.dao import MessageDAO, Run, SessionRunDAO
from edu_doc_agent.events import (
    MessageStartEvent,
    RunEvent,
    RunEventEnvelope,
    RunStreamState,
    TerminalEvent,
    TokenEvent,
    make_stage_event,
    run_events_channel,
    run_stream_state_key,
    terminal_for_run,
)

logger = logging.getLogger(__name__)

KEEPALIVE_INTERVAL_SECONDS = 15.0
PUBSUB_POLL_TIMEOUT_SECONDS = 1.0
REDIS_SUBSCRIBE_TIMEOUT_SECONDS = 2.0
RECONCILE_INTERVAL_SECONDS = 2.0
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

type Execution = tuple[int, int, int]


def _execution(source: Run | RunStreamState | RunEventEnvelope) -> Execution:
    if isinstance(source, Run):
        return source.resume_seq, source.reconcile_attempts, source.stream_attempt
    return source.resume_seq, source.generation, source.attempt


def format_sse(event: RunEvent, execution: Execution, seq: int | None = None) -> str:
    prefix = "" if seq is None else f"id: {':'.join(map(str, (*execution, seq)))}\n"
    return f"{prefix}event: {event.type}\ndata: {event.model_dump_json()}\n\n"


@dataclass
class RunEventStream:
    redis: Redis | None
    run_id: str
    pubsub: PubSub | None = None
    buffered_state: RunStreamState | None = None
    final_message_id: str | None = None

    async def aclose(self) -> None:
        pubsub, self.pubsub = self.pubsub, None
        if pubsub is not None:
            # aclose отключает выделенное соединение и возвращает его в пул.
            with anyio.CancelScope(shield=True), suppress(Exception):
                await pubsub.aclose()

    async def snapshot(self) -> RunStreamState | None:
        self.final_message_id = None
        if self.redis is None:
            return None
        try:
            async with asyncio.timeout(REDIS_SUBSCRIBE_TIMEOUT_SECONDS):
                raw, final_id = await self.redis.hmget(
                    run_stream_state_key(self.run_id), "payload", "final_message_id"
                )
            if raw:
                state = RunStreamState.model_validate_json(raw)
                if state.run_id == self.run_id:
                    if state.terminal and final_id:
                        self.final_message_id = (
                            final_id.decode() if isinstance(final_id, bytes) else final_id
                        )
                    return state
        except (RedisError, TimeoutError, OSError, ValueError):
            logger.warning("Нет снимка Redis для SSE: run_id=%s", self.run_id)
        return None

    async def receive(self, timeout: float) -> RunEventEnvelope | None:
        if self.pubsub is None:
            await asyncio.sleep(timeout)
            return None
        try:
            async with asyncio.timeout(timeout + 0.5):
                message = await self.pubsub.get_message(timeout=timeout)
            if message and message["type"] == "message":
                envelope = RunEventEnvelope.model_validate_json(message["data"])
                if envelope.run_id == self.run_id:
                    return envelope
        except ValueError:
            logger.warning("Некорректное событие SSE: run_id=%s", self.run_id)
        except (RedisError, TimeoutError, OSError):
            logger.warning("Обрыв Pub/Sub для SSE: run_id=%s", self.run_id)
            await self.aclose()
        return None


async def open_run_stream(redis: Redis | None, run_id: UUID | str) -> RunEventStream:
    stream = RunEventStream(redis, str(run_id))
    if redis is None:
        return stream
    channel = run_events_channel(run_id)
    try:
        async with asyncio.timeout(REDIS_SUBSCRIBE_TIMEOUT_SECONDS):
            stream.pubsub = redis.pubsub()
            await stream.pubsub.subscribe(channel)
            ack = await stream.pubsub.get_message(timeout=None)
            if (
                not ack
                or ack["type"] != "subscribe"
                or ack["channel"] not in (channel, channel.encode())
            ):
                raise RedisError("Missing subscription acknowledgement")
        stream.buffered_state = await stream.snapshot()
    except (RedisError, TimeoutError, OSError):
        logger.warning("Недоступна подписка SSE: run_id=%s", run_id)
        await stream.aclose()
    except BaseException:
        await stream.aclose()
        raise
    return stream


class RunStreamResponse(StreamingResponse):
    """Освобождает подписку и при обрыве во время send, вне генератора."""

    def __init__(self, stream: RunEventStream, content: AsyncIterator[str]) -> None:
        super().__init__(content, media_type="text/event-stream", headers=SSE_HEADERS)
        self.stream = stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.stream.aclose()


@dataclass
class _Cursor:
    execution: Execution
    seq: int = 0
    start: MessageStartEvent | None = None
    text: str = ""

    def replay(self, state: RunStreamState) -> list[str]:
        """Снимок заменяет текст. Только последний фрейм покрывает весь снимок."""
        events: list[RunEvent] = []
        if state.stage:
            events.append(state.stage)
        self.start = state.message_start
        self.text = state.reply_buffer
        if self.start:
            events.append(self.start)
            if self.text:
                events.append(TokenEvent(message_id=self.start.message_id, delta=self.text))
        self.seq = state.last_seq
        return [
            format_sse(event, self.execution, self.seq if i == len(events) - 1 else None)
            for i, event in enumerate(events)
        ]

    def accept(self, envelope: RunEventEnvelope) -> str | None:
        event = envelope.event
        if envelope.seq != self.seq + 1 or isinstance(event, TerminalEvent):
            return None
        if isinstance(event, MessageStartEvent):
            self.start, self.text = event, ""
        if isinstance(event, TokenEvent):
            if not self.start or event.message_id != self.start.message_id:
                return None
            self.text += event.delta
        self.seq = envelope.seq
        return format_sse(event, self.execution, self.seq)

    def terminal_frame(self, event: TerminalEvent, state: RunStreamState | None) -> str:
        seq = self.seq + 1
        if state:
            seq = max(seq, state.last_seq + int(state.terminal != event))
        return format_sse(event, self.execution, seq)

    async def finish(
        self,
        run: Run,
        terminal: TerminalEvent,
        messages: MessageDAO,
        state: RunStreamState | None,
        *,
        final_message_id: str | None = None,
    ) -> list[str]:
        """Восстанавливает пропущенный хвост или целиком заменяет расходящийся ответ."""
        frames = []
        question = run.pending_question or {}
        if terminal.type == "waiting_for_input":
            saved = question.get("question")
        elif terminal.type == "done":
            saved = await messages.get_message_content(
                session_id=run.session_id, run_id=run.id, role="assistant", sequence=run.resume_seq
            )
        else:
            saved = None

        if saved is not None and (saved or self.text):
            # Даже совпадающий текст мог прийти от прерванной попытки. Доверяем
            # только ID, который worker подтвердил при публикации исхода.
            start = (
                (state.message_start or self.start)
                if state and state.terminal == terminal
                else None
            )
            if (
                not start
                or start.message_id != final_message_id
                or (start == self.start and not saved.startswith(self.text))
            ):
                kind = question.get("type") or (
                    "report" if run.action in ("check", "generate") else "qa"
                )
                start = MessageStartEvent(message_id=str(uuid4()), kind=kind)
            if start != self.start:
                frames.append(format_sse(start, self.execution))
                self.text = ""
            if tail := saved[len(self.text) :]:
                frames.append(
                    format_sse(TokenEvent(message_id=start.message_id, delta=tail), self.execution)
                )

        frames.append(self.terminal_frame(terminal, state))
        return frames


async def stream_run_events(
    request: Request,
    run: Run,
    stream: RunEventStream,
    dao: SessionRunDAO,
    messages: MessageDAO,
    *,
    keepalive_interval: float = KEEPALIVE_INTERVAL_SECONDS,
) -> AsyncIterator[str]:
    """Проверяет БД при смене попытки, пропуске, завершении и по независимому таймеру."""
    loop = asyncio.get_running_loop()
    last_sent = loop.time()
    cursor = _Cursor(_execution(run))
    state = stream.buffered_state
    initial = True
    queued = False
    try:
        while True:
            changed = cursor.execution != _execution(run)
            if changed:
                cursor = _Cursor(_execution(run))
            if state and _execution(state) != cursor.execution:
                state = None

            terminal = terminal_for_run(run.status, run.error_message)
            if terminal:
                if initial:
                    yield cursor.terminal_frame(terminal, state)
                else:
                    for frame in await cursor.finish(
                        run, terminal, messages, state, final_message_id=stream.final_message_id
                    ):
                        yield frame
                return

            active = run.status == "running" and run.cancel_requested_at is None
            if run.status == "queued" and (changed or not queued):
                yield format_sse(make_stage_event("queued"), cursor.execution, cursor.seq)
                last_sent = loop.time()
            elif active and state and not state.terminal and state.last_seq > cursor.seq:
                for frame in cursor.replay(state):
                    yield frame
                    last_sent = loop.time()
            elif changed and active:
                # EventSource не доставляет фрейм без data. Показываем факт захвата
                # задачи, пока в Redis ещё нет этапа новой попытки.
                claimed = make_stage_event("queued", label="Задача принята в обработку…")
                yield format_sse(claimed, cursor.execution, 0)
                last_sent = loop.time()

            initial = False
            queued = run.status == "queued"
            deadline = loop.time() + RECONCILE_INTERVAL_SECONDS
            refresh = False
            while loop.time() < deadline:
                if await request.is_disconnected():
                    return
                now = loop.time()
                if now - last_sent >= keepalive_interval:
                    yield ": ping\n\n"
                    last_sent = loop.time()
                timeout = min(
                    PUBSUB_POLL_TIMEOUT_SECONDS,
                    deadline - now,
                    last_sent + keepalive_interval - now,
                )
                envelope = await stream.receive(max(0, timeout))
                if envelope is None:
                    continue
                execution = _execution(envelope)
                if execution < cursor.execution:
                    continue
                if execution > cursor.execution or isinstance(envelope.event, TerminalEvent):
                    refresh = True
                    break
                if not active or envelope.seq <= cursor.seq:
                    continue
                frame = cursor.accept(envelope)
                if frame is None:
                    refresh = True
                    break
                yield frame
                last_sent = loop.time()

            # При потере подписки продолжаем получать снимки и проверять исход из БД.
            # При обычном трафике не вычитываем весь накопленный текст по таймеру.
            state = None
            if stream.pubsub is None or refresh:
                state = await stream.snapshot()
                if refresh and state is None:
                    # Без снимка нельзя заполнить разрыв. Не запрашиваем БД на каждую дельту.
                    await stream.aclose()
            run = await dao.get_run(session_id=run.session_id, run_id=run.id)
            if run is None:
                return
            if (
                not refresh
                and stream.pubsub is not None
                and run.status in ("completed", "waiting_for_input")
            ):
                # Плановая сверка могла опередить доставку терминала по Pub/Sub.
                state = await stream.snapshot()
    finally:
        await stream.aclose()
