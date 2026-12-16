"""Публикация событий прогресса запуска в Redis Pub/Sub с батчингом, буфером и fencing."""

import asyncio
import logging
from contextlib import suppress
from typing import Any
from uuid import UUID

from redis.exceptions import RedisError

from edu_doc_agent.dao import SessionRunDAO
from edu_doc_agent.events import (
    RunEvent,
    RunEventEnvelope,
    RunStreamState,
    StageEvent,
    TerminalEvent,
    TerminalEventType,
    TokenEvent,
    make_terminal_event,
    run_events_channel,
    run_stream_state_key,
)

logger = logging.getLogger(__name__)

TOKEN_FLUSH_INTERVAL = 0.075  # 75 мс — группировка мелких токенов
STREAM_STATE_TTL_SECONDS = 1800  # 30 минут для переподключения клиента
REDIS_PUBLISH_TIMEOUT = 1.0

# Атомарная проверка (resume_seq, generation) в Redis Hash, чтобы старое поколение
# воркера не перезаписало буфер нового поколения.
_FENCED_UPDATE_LUA = """
local key = KEYS[1]
local new_resume = tonumber(ARGV[1])
local new_gen = tonumber(ARGV[2])
local payload = ARGV[3]
local ttl = tonumber(ARGV[4])

local old_resume = tonumber(redis.call('HGET', key, 'resume_seq') or '-1')
local old_gen = tonumber(redis.call('HGET', key, 'generation') or '-1')

if old_resume > new_resume or (old_resume == new_resume and old_gen > new_gen) then
    return 0
end

redis.call('HSET', key, 'resume_seq', new_resume, 'generation', new_gen, 'payload', payload)
redis.call('EXPIRE', key, ttl)
return 1
"""


class RunEventPublisher:
    """Публикует события одного шага запуска в Redis Pub/Sub и обновляет буфер состояния."""

    def __init__(
        self,
        *,
        redis: Any | None,
        dao: SessionRunDAO | None,
        run_id: UUID | str,
        resume_seq: int,
        generation: int,
        flush_interval: float = TOKEN_FLUSH_INTERVAL,
        ttl_seconds: int = STREAM_STATE_TTL_SECONDS,
    ) -> None:
        self._redis = redis
        self._dao = dao
        self._run_id = UUID(str(run_id)) if not isinstance(run_id, UUID) else run_id
        self._run_id_str = str(self._run_id)
        self._resume_seq = resume_seq
        self._generation = generation
        self._flush_interval = flush_interval
        self._ttl_seconds = ttl_seconds

        self._channel = run_events_channel(self._run_id_str)
        self._state_key = run_stream_state_key(self._run_id_str)
        self._state = RunStreamState(
            run_id=self._run_id_str,
            resume_seq=resume_seq,
            generation=generation,
        )
        self._seq = 0
        self._token_buffer: list[str] = []
        self._flush_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._fenced = False

    async def emit(self, event: RunEvent) -> None:
        """Принимает событие от графа: токены буферизует, этапы отправляет сразу."""
        if self._redis is None or self._fenced:
            return
        if isinstance(event, TokenEvent):
            async with self._lock:
                self._token_buffer.append(event.delta)
                if self._flush_task is None or self._flush_task.done():
                    self._flush_task = asyncio.create_task(self._delayed_flush())
            return

        await self.flush()
        async with self._lock:
            await self._publish_locked(event)

    async def _delayed_flush(self) -> None:
        try:
            await asyncio.sleep(self._flush_interval)
            await self.flush()
        except asyncio.CancelledError:
            pass

    async def flush(self) -> None:
        """Сбрасывает накопленные токены в Redis одним событием."""
        async with self._lock:
            await self._flush_locked()

    async def _flush_locked(self) -> None:
        if not self._token_buffer:
            return
        delta = "".join(self._token_buffer)
        self._token_buffer.clear()
        await self._publish_locked(TokenEvent(delta=delta))

    async def aclose(self) -> None:
        """Отменяет таймер батчинга и отправляет оставшиеся токены."""
        task = self._flush_task
        self._flush_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await self.flush()

    async def _is_cancelled(self) -> bool:
        if self._dao is None:
            return False
        try:
            return await self._dao.cancellation_pending(
                self._run_id, self._resume_seq, self._generation
            )
        except Exception:
            return False

    async def _publish_locked(self, event: RunEvent) -> None:
        if self._redis is None or self._fenced:
            return
        if not isinstance(event, TerminalEvent) and await self._is_cancelled():
            self._fenced = True
            return

        self._seq += 1
        self._state.last_seq = self._seq
        if isinstance(event, StageEvent):
            self._state.stage = event
        elif isinstance(event, TokenEvent):
            self._state.reply_buffer += event.delta
        elif isinstance(event, TerminalEvent):
            self._state.terminal = event

        envelope = RunEventEnvelope(
            run_id=self._run_id_str,
            resume_seq=self._resume_seq,
            generation=self._generation,
            seq=self._seq,
            event=event,
        )

        try:
            async with asyncio.timeout(REDIS_PUBLISH_TIMEOUT):
                accepted = await self._redis.eval(
                    _FENCED_UPDATE_LUA,
                    1,
                    self._state_key,
                    str(self._resume_seq),
                    str(self._generation),
                    self._state.model_dump_json(),
                    str(self._ttl_seconds),
                )
                if not accepted:
                    self._fenced = True
                    logger.warning(
                        "Событие отброшено fencing'ом Redis: run_id=%s, resume_seq=%d, gen=%d",
                        self._run_id_str,
                        self._resume_seq,
                        self._generation,
                    )
                    return
                await self._redis.publish(self._channel, envelope.model_dump_json())
        except (RedisError, TimeoutError, OSError) as exc:
            logger.warning(
                "Не удалось опубликовать событие прогресса в Redis (fail-open): run_id=%s, err=%s",
                self._run_id_str,
                exc,
            )


async def publish_terminal_event(
    *,
    redis: Any | None,
    run_id: UUID | str,
    resume_seq: int,
    generation: int,
    event_type: TerminalEventType,
    error_message: str | None = None,
    ttl_seconds: int = STREAM_STATE_TTL_SECONDS,
) -> None:
    """Публикует терминальное событие после фиксации статуса в PostgreSQL (fail-open)."""
    if redis is None:
        return

    run_id_str = str(run_id)
    channel = run_events_channel(run_id_str)
    state_key = run_stream_state_key(run_id_str)
    terminal = make_terminal_event(event_type, error_message=error_message)

    try:
        async with asyncio.timeout(REDIS_PUBLISH_TIMEOUT):
            raw_payload = await redis.hget(state_key, "payload")
            if raw_payload:
                if isinstance(raw_payload, bytes):
                    raw_payload = raw_payload.decode("utf-8")
                state = RunStreamState.model_validate_json(raw_payload)
                if (state.resume_seq, state.generation) > (resume_seq, generation):
                    return
                if (state.resume_seq, state.generation) < (resume_seq, generation):
                    state = RunStreamState(
                        run_id=run_id_str, resume_seq=resume_seq, generation=generation
                    )
            else:
                state = RunStreamState(
                    run_id=run_id_str, resume_seq=resume_seq, generation=generation
                )

            state.last_seq += 1
            state.terminal = terminal
            envelope = RunEventEnvelope(
                run_id=run_id_str,
                resume_seq=resume_seq,
                generation=generation,
                seq=state.last_seq,
                event=terminal,
            )
            accepted = await redis.eval(
                _FENCED_UPDATE_LUA,
                1,
                state_key,
                str(resume_seq),
                str(generation),
                state.model_dump_json(),
                str(ttl_seconds),
            )
            if not accepted:
                return
            await redis.publish(channel, envelope.model_dump_json())
    except (RedisError, TimeoutError, OSError, ValueError) as exc:
        logger.warning(
            "Не удалось опубликовать терминальное событие '%s' в Redis (fail-open): "
            "run_id=%s, err=%s",
            event_type,
            run_id_str,
            exc,
        )
