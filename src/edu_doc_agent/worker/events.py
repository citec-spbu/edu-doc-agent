"""Публикация событий прогресса запуска в Redis Pub/Sub и буфер переподключения."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

from edu_doc_agent.dao import Run, SessionRunDAO
from edu_doc_agent.events import (
    MessageStartEvent,
    RunEvent,
    TerminalEvent,
    TokenEvent,
    run_events_channel,
    run_stream_state_key,
    terminal_for_run,
)

logger = logging.getLogger(__name__)

TOKEN_FLUSH_INTERVAL = 0.075
STREAM_STATE_TTL_SECONDS = 1800
REDIS_PUBLISH_TIMEOUT = 0.1

# Единственная операция Redis под FOR SHARE. Сначала проверяем право на запись,
# затем в том же скрипте назначаем номер, обновляем снимок и публикуем событие.
_FENCED_PUBLISH_LUA = """
local key = KEYS[1]
local resume, gen, attempt = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local final_message_id = ARGV[5]
local event = cjson.decode(ARGV[6])
local kind = event.type
local payload = redis.call('HGET', key, 'payload')
local state = payload and cjson.decode(payload)
if state then
    -- Сериализованный RunStreamState может содержать явный JSON null.
    if state.terminal == cjson.null then state.terminal = nil end
    if state.message_start == cjson.null then state.message_start = nil end
    local old = {state.resume_seq, state.generation, state.attempt or -1}
    for i, value in ipairs({resume, gen, attempt}) do
        if old[i] > value then return 0 end
        if old[i] < value then
            state = nil
            break
        end
    end
end

if not state then
    state = {run_id=ARGV[1], resume_seq=resume, generation=gen, attempt=attempt,
             last_seq=0, reply_buffer=''}
elseif state.terminal then
    -- Отменить можно и уже приостановленный шаг.
    if state.terminal.type ~= 'waiting_for_input' or kind ~= 'cancelled' then return 0 end
end

if kind == 'stage' then
    state.stage = event
elseif kind == 'message_start' then
    state.message_start = event
    state.reply_buffer = ''
elseif kind == 'token' then
    if not state.message_start or state.message_start.message_id ~= event.message_id then
        return 0
    end
    state.reply_buffer = state.reply_buffer .. event.delta
elseif kind == 'done' or kind == 'waiting_for_input' or kind == 'failed' or kind == 'cancelled' then
    state.terminal = event
else
    return 0
end

state.last_seq = state.last_seq + 1
local envelope = {run_id=ARGV[1], resume_seq=resume, generation=gen, attempt=attempt,
                  seq=state.last_seq, event=event}
redis.call('HSET', key, 'resume_seq', resume, 'generation', gen, 'attempt', attempt,
           'last_seq', state.last_seq, 'has_terminal', state.terminal and 1 or 0,
           'payload', cjson.encode(state), 'final_message_id', final_message_id)
redis.call('EXPIRE', key, ARGV[7])
redis.call('PUBLISH', KEYS[2], cjson.encode(envelope))
return state.last_seq
"""


async def _fenced_publish(
    *,
    redis: Any,
    run_id: UUID | str,
    resume_seq: int,
    generation: int,
    attempt: int,
    event: RunEvent,
    final_message_id: str | None = None,
    ttl_seconds: int = STREAM_STATE_TTL_SECONDS,
) -> bool:
    # Включая получение соединения. У пула ARQ retry_on_timeout=False, retry=None.
    async with asyncio.timeout(REDIS_PUBLISH_TIMEOUT):
        seq = await redis.eval(
            _FENCED_PUBLISH_LUA,
            2,
            run_stream_state_key(run_id),
            run_events_channel(run_id),
            str(run_id),
            resume_seq,
            generation,
            attempt,
            final_message_id or "",
            event.model_dump_json(),
            ttl_seconds,
        )
        return bool(seq)


class RunEventPublisher:
    """Сериализует публикации одной попытки, включая таймер отложенной отправки."""

    def __init__(
        self,
        *,
        redis: Any | None,
        dao: SessionRunDAO,
        run_id: UUID,
        resume_seq: int,
        generation: int,
        attempt: int,
        stop: asyncio.Event,
        lease_valid: Callable[[], bool],
        flush_interval: float = TOKEN_FLUSH_INTERVAL,
    ) -> None:
        self._redis = redis
        self._dao = dao
        self._run_id = run_id
        self._resume_seq = resume_seq
        self._generation = generation
        self._attempt = attempt
        self._stop = stop
        self._lease_valid = lease_valid
        self._owner = asyncio.current_task()
        self._flush_interval = flush_interval
        self.message_id: str | None = None
        self._first = False
        self._buffer: list[str] = []
        self._timer: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def _halt(self) -> None:
        self._stop.set()
        self._buffer.clear()
        if self._owner is not None and self._owner is not asyncio.current_task():
            self._owner.cancel()
        raise asyncio.CancelledError

    async def check_cancel(self) -> None:
        task = asyncio.current_task()
        if (
            self._stop.is_set()
            or not self._lease_valid()
            or (self._owner is not None and self._owner.cancelling())
        ):
            self._halt()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError

    async def emit(self, event: RunEvent) -> None:
        async with self._lock:
            await self.check_cancel()
            if isinstance(event, MessageStartEvent):
                # Даже при отключённой публикации граф может начать новую попытку.
                self.message_id = event.message_id
                self._buffer.clear()
                await self._stop_timer()
                self._first = True
            elif self._redis is None or isinstance(event, TerminalEvent):
                return
            elif isinstance(event, TokenEvent):
                if event.message_id != self.message_id:
                    return
                if not self._first:
                    self._buffer.append(event.delta)
                    if self._timer is None:
                        self._timer = asyncio.create_task(self._delayed_flush())
                    return
                self._first = False
            else:
                await self._stop_timer()
                await self._flush_locked()
            await self._publish_locked(event)

    async def _delayed_flush(self) -> None:
        await asyncio.sleep(self._flush_interval)
        async with self._lock:
            try:
                await self._flush_locked()
            finally:
                self._timer = None

    async def _stop_timer(self) -> None:
        task, self._timer = self._timer, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _flush_locked(self) -> None:
        if self._buffer and self.message_id is not None:
            event = TokenEvent(message_id=self.message_id, delta="".join(self._buffer))
            self._buffer.clear()
            await self._publish_locked(event)

    async def flush(self) -> None:
        async with self._lock:
            await self._stop_timer()
            await self._flush_locked()
            await self.check_cancel()

    async def aclose(self) -> None:
        """После ошибки или отмены не досылаем незавершённый текст."""
        self._redis = None
        self._buffer.clear()
        await self._stop_timer()

    async def _publish_locked(self, event: RunEvent) -> None:
        if self._redis is None:
            return
        await self.check_cancel()
        try:
            async with self._dao.guard_graph_write(
                self._run_id, self._resume_seq, self._generation, attempt=self._attempt
            ) as authorized:
                if not authorized:
                    self._halt()
                await self.check_cancel()
                accepted = await _fenced_publish(
                    redis=self._redis,
                    run_id=self._run_id,
                    resume_seq=self._resume_seq,
                    generation=self._generation,
                    attempt=self._attempt,
                    event=event,
                )
            if accepted:
                return
        except Exception as exc:
            # Не повторяем EVAL с неизвестным исходом и не логируем данные соединения.
            logger.warning("Ошибка публикации run_id=%s (%s)", self._run_id, type(exc).__name__)
        self._redis = None
        self._buffer.clear()
        logger.warning("Поток прогресса отключён: run_id=%s", self._run_id)


async def publish_terminal_event(
    redis: Any | None, run: Run, *, final_message_id: str | None = None
) -> None:
    """Статус и идентификатор берутся из одной зафиксированной строки."""
    event = terminal_for_run(run.status, run.error_message)
    if redis is None or event is None:
        return
    try:
        await _fenced_publish(
            redis=redis,
            run_id=run.id,
            resume_seq=run.resume_seq,
            generation=run.reconcile_attempts,
            attempt=run.stream_attempt,
            event=event,
            final_message_id=final_message_id,
        )
    except Exception as exc:
        logger.warning("Ошибка отправки %s run_id=%s (%s)", event.type, run.id, type(exc).__name__)


async def publish_committed_runs(
    redis: Any | None,
    dao: SessionRunDAO,
    run_ids: Sequence[UUID],
    *,
    step: tuple[int, int] | None = None,
    final_message_id: str | None = None,
) -> None:
    if redis is None or not run_ids:
        return
    try:
        runs = await dao.get_terminal_runs(run_ids)
    except Exception as exc:
        logger.warning("Не удалось прочитать исходы запусков (%s)", type(exc).__name__)
        return
    await asyncio.gather(
        *(
            publish_terminal_event(redis, run, final_message_id=final_message_id)
            for run in runs
            if step is None or step == (run.resume_seq, run.reconcile_attempts)
        )
    )
