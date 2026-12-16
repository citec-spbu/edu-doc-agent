"""SSE-стриминг событий прогресса запуска из Redis Pub/Sub."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi import Request
from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError

from edu_doc_agent.dao import Run
from edu_doc_agent.events import (
    RunEvent,
    RunEventEnvelope,
    RunStreamState,
    TerminalEvent,
    TerminalEventType,
    TokenEvent,
    make_stage_event,
    make_terminal_event,
    run_events_channel,
    run_stream_state_key,
)

logger = logging.getLogger(__name__)

KEEPALIVE_INTERVAL_SECONDS = 15.0
PUBSUB_POLL_TIMEOUT_SECONDS = 1.0
REDIS_SUBSCRIBE_TIMEOUT_SECONDS = 2.0

_DB_STATUS_TO_TERMINAL: dict[str, TerminalEventType] = {
    "completed": "done",
    "waiting_for_input": "waiting_for_input",
    "failed": "failed",
    "cancelled": "cancelled",
}

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


@dataclass
class RunEventStream:
    """Открытая подписка Redis Pub/Sub и снимок буфера, полученные до чтения БД."""

    channel: str
    pubsub: PubSub | None
    buffered_state: RunStreamState | None

    async def aclose(self) -> None:
        if self.pubsub is None:
            return
        pubsub = self.pubsub
        self.pubsub = None
        with suppress(Exception):
            await pubsub.unsubscribe(self.channel)
        with suppress(Exception):
            await pubsub.aclose()


def format_sse(event: RunEvent) -> str:
    """Форматирует событие в стандартный фрейм Server-Sent Events."""
    return f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"


async def open_run_stream(redis: Redis | None, run_id: UUID | str) -> RunEventStream:
    """Подписывается на канал запуска и читает буфер переподключения до проверки БД."""
    channel = run_events_channel(run_id)
    if redis is None:
        return RunEventStream(channel=channel, pubsub=None, buffered_state=None)
    state_key = run_stream_state_key(run_id)
    pubsub: PubSub | None = None
    buffered_state: RunStreamState | None = None

    try:
        async with asyncio.timeout(REDIS_SUBSCRIBE_TIMEOUT_SECONDS):
            pubsub = redis.pubsub()
            await pubsub.subscribe(channel)
            raw_payload = await redis.hget(state_key, "payload")
            if raw_payload:
                if isinstance(raw_payload, bytes):
                    raw_payload = raw_payload.decode("utf-8")
                buffered_state = RunStreamState.model_validate_json(raw_payload)
    except (RedisError, TimeoutError, OSError, ValueError) as exc:
        logger.warning(
            "Не удалось открыть Redis-подписку для SSE (run_id=%s): %s",
            run_id,
            exc,
        )
        if pubsub is not None:
            with suppress(Exception):
                await pubsub.aclose()
            pubsub = None

    return RunEventStream(channel=channel, pubsub=pubsub, buffered_state=buffered_state)


async def stream_run_events(
    request: Request,
    run: Run,
    stream: RunEventStream,
    *,
    keepalive_interval: float = KEEPALIVE_INTERVAL_SECONDS,
) -> AsyncIterator[str]:
    """Генератор SSE-событий для одного запуска с гарантированной очисткой подписки."""
    try:
        # 1. Если запуск в БД уже завершён или ждёт ввода — сразу закрываем поток.
        terminal_type = _DB_STATUS_TO_TERMINAL.get(run.status)
        if terminal_type is not None:
            yield format_sse(make_terminal_event(terminal_type, error_message=run.error_message))
            return

        # 2. Отдаём актуальный буфер при переподключении, если он относится к текущему шагу.
        current_gen = (run.resume_seq, run.reconcile_attempts)
        last_seq = 0
        state = stream.buffered_state
        if state is not None and (state.resume_seq, state.generation) >= current_gen:
            current_gen = (state.resume_seq, state.generation)
            last_seq = state.last_seq
            if state.stage is not None:
                yield format_sse(state.stage)
            if state.reply_buffer:
                yield format_sse(TokenEvent(delta=state.reply_buffer))
            if state.terminal is not None:
                yield format_sse(state.terminal)
                return
        elif run.status == "queued":
            yield format_sse(make_stage_event("queued"))

        if stream.pubsub is None:
            return

        # 3. Читаем живые события из Redis Pub/Sub и шлём keep-alive раз в ~15 с.
        loop = asyncio.get_running_loop()
        last_sent = loop.time()

        while True:
            if await request.is_disconnected():
                return

            try:
                message: dict[str, Any] | None = await stream.pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=PUBSUB_POLL_TIMEOUT_SECONDS,
                )
            except (RedisError, OSError) as exc:
                logger.warning(
                    "Обрыв Redis Pub/Sub во время SSE-стрима (run_id=%s): %s",
                    run.id,
                    exc,
                )
                return

            now = loop.time()
            if message is None:
                if now - last_sent >= keepalive_interval:
                    yield ": ping\n\n"
                    last_sent = now
                continue

            raw_data = message.get("data")
            if isinstance(raw_data, bytes):
                raw_data = raw_data.decode("utf-8", errors="replace")
            if not isinstance(raw_data, str):
                continue

            try:
                envelope = RunEventEnvelope.model_validate_json(raw_data)
            except ValueError:
                continue

            env_gen = (envelope.resume_seq, envelope.generation)
            if env_gen < current_gen:
                continue
            if env_gen > current_gen:
                current_gen = env_gen
                last_seq = 0
            if envelope.seq <= last_seq:
                continue

            last_seq = envelope.seq
            yield format_sse(envelope.event)
            last_sent = now

            if isinstance(envelope.event, TerminalEvent):
                return
    finally:
        await stream.aclose()
