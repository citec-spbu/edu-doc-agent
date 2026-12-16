"""Публикация событий прогресса запуска в Redis Pub/Sub с батчингом, буфером и fencing."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any
from uuid import UUID

from redis.exceptions import RedisError

from edu_doc_agent.events import (
    RunEvent,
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

# Атомарно проверяет fencing (resume_seq, generation), инкрементирует last_seq,
# обновляет буфер переподключения и публикует событие в Pub/Sub.
_FENCED_PUBLISH_LUA = """
local state_key = KEYS[1]
local channel = KEYS[2]
local run_id = ARGV[1]
local new_resume = tonumber(ARGV[2])
local new_gen = tonumber(ARGV[3])
local event_json = ARGV[4]
local ttl = tonumber(ARGV[5])

local cur = redis.call('HMGET', state_key, 'resume_seq', 'generation',
'last_seq', 'has_terminal', 'payload')
local old_resume = tonumber(cur[1] or '-1')
local old_gen = tonumber(cur[2] or '-1')
local old_seq = tonumber(cur[3] or '0')
local has_terminal = tonumber(cur[4] or '0')
local old_payload = cur[5]

if old_resume > new_resume or (old_resume == new_resume and old_gen > new_gen) then
    return 0
end

local event = cjson.decode(event_json)
local is_terminal = (event['type'] ~= 'stage' and event['type'] ~= 'token')
local same_gen = (old_resume == new_resume and old_gen == new_gen)

if same_gen and has_terminal == 1 then
    return 0
end

local state
local new_seq
if same_gen and old_payload then
    state = cjson.decode(old_payload)
    new_seq = old_seq + 1
else
    state = {
        run_id = run_id,
        resume_seq = new_resume,
        generation = new_gen,
        last_seq = 0,
        reply_buffer = '',
    }
    new_seq = 1
end

state['last_seq'] = new_seq
if event['type'] == 'stage' then
    state['stage'] = event
elseif event['type'] == 'token' then
    state['reply_buffer'] = (state['reply_buffer'] or '') .. (event['delta'] or '')
else
    state['terminal'] = event
end

local envelope = {
    run_id = run_id,
    resume_seq = new_resume,
    generation = new_gen,
    seq = new_seq,
    event = event,
}

redis.call(
    'HSET',
    state_key,
    'resume_seq', new_resume,
    'generation', new_gen,
    'last_seq', new_seq,
    'has_terminal', is_terminal and 1 or 0,
    'payload', cjson.encode(state)
)
redis.call('EXPIRE', state_key, ttl)
redis.call('PUBLISH', channel, cjson.encode(envelope))
return new_seq
"""


async def _fenced_publish(
    *,
    redis: Any,
    run_id: str,
    resume_seq: int,
    generation: int,
    event: RunEvent,
    ttl_seconds: int = STREAM_STATE_TTL_SECONDS,
) -> bool:
    """Атомарно обновляет буфер и публикует событие в Redis. Возвращает False при fencing."""
    async with asyncio.timeout(REDIS_PUBLISH_TIMEOUT):
        seq = await redis.eval(
            _FENCED_PUBLISH_LUA,
            2,
            run_stream_state_key(run_id),
            run_events_channel(run_id),
            run_id,
            str(resume_seq),
            str(generation),
            event.model_dump_json(),
            str(ttl_seconds),
        )
        return bool(seq)


class RunEventPublisher:
    """Публикует события одного шага запуска в Redis Pub/Sub и обновляет буфер состояния."""

    def __init__(
        self,
        *,
        redis: Any | None,
        is_cancelled: Callable[[], Awaitable[bool]] | None = None,
        run_id: UUID | str,
        resume_seq: int,
        generation: int,
        flush_interval: float = TOKEN_FLUSH_INTERVAL,
        ttl_seconds: int = STREAM_STATE_TTL_SECONDS,
    ) -> None:
        self._redis = redis
        self._is_cancelled_cb = is_cancelled
        self._run_id_str = str(run_id)
        self._resume_seq = resume_seq
        self._generation = generation
        self._flush_interval = flush_interval
        self._ttl_seconds = ttl_seconds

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
        if self._is_cancelled_cb is None:
            return False
        try:
            return await self._is_cancelled_cb()
        except Exception:
            return False

    async def _publish_locked(self, event: RunEvent) -> None:
        if self._redis is None or self._fenced:
            return
        if not isinstance(event, TerminalEvent) and await self._is_cancelled():
            self._fenced = True
            return

        try:
            accepted = await _fenced_publish(
                redis=self._redis,
                run_id=self._run_id_str,
                resume_seq=self._resume_seq,
                generation=self._generation,
                event=event,
                ttl_seconds=self._ttl_seconds,
            )
            if not accepted:
                self._fenced = True
                logger.warning(
                    "Событие отброшено fencing'ом Redis: run_id=%s, resume_seq=%d, gen=%d",
                    self._run_id_str,
                    self._resume_seq,
                    self._generation,
                )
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
    terminal = make_terminal_event(event_type, error_message=error_message)
    try:
        await _fenced_publish(
            redis=redis,
            run_id=run_id_str,
            resume_seq=resume_seq,
            generation=generation,
            event=terminal,
            ttl_seconds=ttl_seconds,
        )
    except (RedisError, TimeoutError, OSError) as exc:
        logger.warning(
            "Не удалось опубликовать терминальное событие '%s' в Redis (fail-open): "
            "run_id=%s, err=%s",
            event_type,
            run_id_str,
            exc,
        )
