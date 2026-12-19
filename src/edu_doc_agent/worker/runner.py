"""Инфраструктурная обёртка (Runner) для запуска бизнес-логики/графа с фиксацией статусов в БД."""

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from typing import Any
from uuid import UUID

from edu_doc_agent.dao import SessionRunDAO
from edu_doc_agent.dao.storage import LocalFileStorage
from edu_doc_agent.worker.events import publish_committed_runs
from edu_doc_agent.worker.outcomes import (
    CompletedOutcome,
    RunOutcome,
    WaitingForInputOutcome,
)

_ERROR_INTERNAL = "Внутренняя ошибка при обработке задачи."
_ERROR_TIMEOUT = "Превышено допустимое время выполнения задачи."
_ERROR_CANCELLED_LAST_TRY = "Обработка задачи прервана, попытки выполнения исчерпаны."
_CANCEL_POLL_INTERVAL = 0.25

logger = logging.getLogger(__name__)

# Бизнес-функция принимает session_id (опционально run_id),
# а для resume — также is_resume и resume_seq.
BusinessCallable = Callable[..., Awaitable[RunOutcome | None]]


async def _finish_status_update[T](operation: Coroutine[Any, Any, T]) -> T:
    """Дожидается операции БД даже при повторной отмене, затем распространяет отмену."""
    task = asyncio.create_task(operation)
    cancellation = None
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            cancellation = exc
        except Exception as exc:
            if cancellation is None:
                raise
            logger.exception("Status update failed while worker cancellation was pending")
            raise cancellation from exc
        else:
            if cancellation is not None:
                raise cancellation
            return result


async def _stop_heartbeat(task: asyncio.Task[None] | None) -> None:
    """Отменяет heartbeat_task и дожидается её завершения даже при повторном CancelledError."""
    if task is None:
        return
    task.cancel()
    current = asyncio.current_task()
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            # shield может завершиться одновременно с heartbeat. Сначала
            # сохраняем отмену самого Runner, затем проверяем дочернюю задачу.
            if current is not None and current.cancelling():
                cancellation = exc
            if task.done():
                break
    try:
        with suppress(asyncio.CancelledError):
            task.result()
    finally:
        if cancellation is not None:
            raise cancellation


class SessionRunner:
    """Управляет жизненным циклом Run вокруг вызова бизнес-логики."""

    def __init__(
        self,
        dao: SessionRunDAO,
        heartbeat_interval: float | None = 30.0,
        *,
        lease_timeout: float = 120.0,
        workspace_storage: LocalFileStorage | None = None,
        redis: Any | None = None,
    ) -> None:
        if lease_timeout <= 0:
            raise ValueError("lease_timeout must be positive")
        self._dao = dao
        self._heartbeat_interval = heartbeat_interval
        self._lease_timeout = lease_timeout
        self._workspace_storage = workspace_storage
        self._redis = redis

    async def _heartbeat_loop(
        self,
        run_id: UUID,
        interval: float,
        expected_reconcile_attempts: int,
        on_lease_lost: Callable[[], None] | None = None,
        *,
        expected_resume_seq: int,
        lease_deadline: float,
        on_lease_renewed: Callable[[float], None],
    ) -> None:
        """Продлевает lease; без подтверждения БД останавливает работу к локальному сроку."""
        loop = asyncio.get_running_loop()
        op_timeout = min(interval, 10.0)
        next_pulse = lease_deadline - self._lease_timeout + interval
        while True:
            try:
                # Срок охватывает и ожидание следующего пульса, и запрос БД.
                async with asyncio.timeout_at(lease_deadline):
                    await asyncio.sleep(max(0, next_pulse - loop.time()))
                    request_started = loop.time()
                    next_pulse = request_started + interval
                    try:
                        async with asyncio.timeout(op_timeout):
                            updated = await self._dao.touch_heartbeat(
                                run_id,
                                expected_reconcile_attempts=expected_reconcile_attempts,
                                expected_resume_seq=expected_resume_seq,
                            )
                    except Exception:
                        logger.warning(
                            "Не удалось обновить heartbeat для run_id=%s",
                            run_id,
                            exc_info=True,
                        )
                        continue
            except TimeoutError:
                logger.warning(
                    "Локальный lease истёк без подтверждения heartbeat: run_id=%s",
                    run_id,
                )
                if on_lease_lost is not None:
                    on_lease_lost()
                return

            if not updated or loop.time() >= lease_deadline:
                logger.warning(
                    "Остановка heartbeat: lease потерян или run_id=%s больше не в 'running'",
                    run_id,
                )
                if on_lease_lost is not None:
                    on_lease_lost()
                return
            # Начало запроса предшествует записи clock_timestamp() в БД.
            # Отсчёт от получения ответа мог бы продлить локальный lease сверх БД.
            lease_deadline = request_started + self._lease_timeout
            on_lease_renewed(lease_deadline)

    async def execute(
        self,
        session_id: str,
        run_id: UUID | str,
        logic_callable: BusinessCallable,
        job_try: int = 1,
        max_tries: int = 3,
        execution_timeout: float | None = None,
        job_deadline: float | None = None,
        *,
        expected_reconcile_attempts: int = 0,
        is_resume: bool = False,
        resume_seq: int = 0,
    ) -> dict[str, str]:
        """Атомарно переводит Run в 'running', вызывает бизнес-логику и фиксирует исход."""
        run_uuid = UUID(str(run_id)) if not isinstance(run_id, UUID) else run_id

        lease_token: int | None = None
        lease_lost = False
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        lease_deadline = loop.time()
        heartbeat_enabled = self._heartbeat_interval is not None and self._heartbeat_interval > 0
        is_last_try = job_try >= max_tries

        async def claim_run() -> None:
            nonlocal lease_token, lease_deadline
            lease_deadline = loop.time() + self._lease_timeout
            lease_token = await self._dao.claim_run_for_execution(
                run_uuid,
                expected_reconcile_attempts=expected_reconcile_attempts,
                expected_resume_seq=resume_seq,
            )

        async def finish_cancellation() -> bool:
            if lease_token is None or lease_lost:
                return False
            return await commit_terminal(
                self._dao.finish_requested_cancellation(
                    run_uuid, resume_seq, lease_token, storage=self._workspace_storage
                )
            )

        def cancelled_result() -> dict[str, str]:
            return {"status": "cancelled", "session_id": session_id, "run_id": str(run_uuid)}

        async def commit_terminal(
            operation: Coroutine[Any, Any, bool], *, final_message_id: str | None = None
        ) -> bool:
            # Внутри _finish_status_update: отмена job не теряет уже записанный исход.
            changed = await operation
            if changed and lease_token is not None:
                await publish_committed_runs(
                    self._redis,
                    self._dao,
                    [run_uuid],
                    step=(resume_seq, lease_token),
                    final_message_id=final_message_id,
                )
            return changed

        try:
            await _finish_status_update(claim_run())
            if lease_token is None:
                logger.warning(
                    "Пропуск выполнения: run_id=%s (session_id=%s) "
                    "не находится в 'queued', шаг или поколение задачи устарели",
                    run_uuid,
                    session_id,
                )
                return {
                    "status": "skipped",
                    "session_id": session_id,
                    "run_id": str(run_uuid),
                }

            logger.info(
                "Запущено выполнение сессии: session_id=%s, run_id=%s (попытка %d/%d)",
                session_id,
                run_uuid,
                job_try,
                max_tries,
            )

            if heartbeat_enabled and loop.time() >= lease_deadline:
                return {
                    "status": "conflict",
                    "session_id": session_id,
                    "run_id": str(run_uuid),
                }

            async def invoke_logic() -> RunOutcome:
                params = inspect.signature(logic_callable).parameters
                accepted_keywords = {
                    param.name
                    for param in params.values()
                    if param.kind
                    in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                }
                accepts_resume_kwargs = is_resume and any(
                    param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
                )
                context = {"is_resume": is_resume, "resume_seq": resume_seq}
                kwargs: dict[str, Any] = {
                    key: value
                    for key, value in context.items()
                    if accepts_resume_kwargs or key in accepted_keywords
                }
                if is_resume and kwargs.keys() != context.keys():
                    raise TypeError("Resume business callable must accept is_resume and resume_seq")
                if "run_id" in accepted_keywords:
                    kwargs["run_id"] = run_uuid
                if "generation" in accepted_keywords:
                    kwargs["generation"] = lease_token

                if "stop" in accepted_keywords:
                    kwargs["stop"] = stop
                if "lease_valid" in accepted_keywords:
                    kwargs["lease_valid"] = lambda: (
                        not heartbeat_enabled or loop.time() < lease_deadline
                    )

                outcome = await logic_callable(session_id, **kwargs)
                if outcome is None:
                    return CompletedOutcome()
                if not isinstance(outcome, (CompletedOutcome, WaitingForInputOutcome)):
                    raise TypeError(f"Unsupported business outcome: {type(outcome).__name__}")
                return outcome

            logic_task = asyncio.create_task(invoke_logic())

            async def watch_cancellation() -> None:
                while not logic_task.done():
                    await asyncio.sleep(_CANCEL_POLL_INTERVAL)
                    try:
                        pending = await self._dao.cancellation_pending(
                            run_uuid, resume_seq, lease_token
                        )
                    except Exception:
                        logger.warning(
                            "Не удалось проверить отмену run_id=%s", run_uuid, exc_info=True
                        )
                        continue
                    if pending:
                        stop.set()
                        logic_task.cancel()
                        return

            cancel_watch = asyncio.create_task(watch_cancellation())
            final_status = "completed"
            transitioned = False
            business_succeeded = False

            def _handle_lease_lost() -> None:
                nonlocal lease_lost
                if lease_lost or transitioned:
                    return
                lease_lost = True
                stop.set()
                if not logic_task.done():
                    logic_task.cancel()

            lease_timer: asyncio.TimerHandle | None = None

            def _renew_lease_timer(deadline: float) -> None:
                nonlocal lease_timer, lease_deadline
                if lease_lost or transitioned:
                    return
                lease_deadline = deadline
                if lease_timer is not None:
                    lease_timer.cancel()
                # Этот callback не ждёт отмены heartbeat или очистки сессии БД.
                lease_timer = loop.call_at(deadline, _handle_lease_lost)

            heartbeat_task: asyncio.Task[None] | None = None
            if heartbeat_enabled:
                _renew_lease_timer(lease_deadline)
                heartbeat_task = asyncio.create_task(
                    self._heartbeat_loop(
                        run_uuid,
                        self._heartbeat_interval,
                        lease_token,
                        on_lease_lost=_handle_lease_lost,
                        expected_resume_seq=resume_seq,
                        lease_deadline=lease_deadline,
                        on_lease_renewed=_renew_lease_timer,
                    )
                )

            try:
                try:
                    # По умолчанию длительность job ограничивает только ARQ.
                    async with asyncio.timeout(execution_timeout):
                        outcome = await logic_task
                    business_succeeded = True
                    # Подавленная отмена не даёт права завершить run.
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise asyncio.CancelledError
                    if stop.is_set():
                        raise asyncio.CancelledError
                    if heartbeat_enabled and loop.time() >= lease_deadline:
                        _handle_lease_lost()
                    if lease_lost:
                        return {
                            "status": "conflict",
                            "session_id": session_id,
                            "run_id": str(run_uuid),
                        }

                    checkpoint = (
                        {"graph_thread_id": outcome.graph_thread_id}
                        if outcome.graph_thread_id
                        else {}
                    )
                    if isinstance(outcome, WaitingForInputOutcome):
                        final_status = "waiting_for_input"
                        transitioned = await _finish_status_update(
                            commit_terminal(
                                self._dao.mark_run_waiting_for_input(
                                    run_uuid,
                                    pending_question=outcome.question.to_dict(),
                                    expected_reconcile_attempts=lease_token,
                                    expected_resume_seq=resume_seq,
                                    files=outcome.files,
                                    **checkpoint,
                                ),
                                final_message_id=outcome.stream_message_id,
                            )
                        )
                    else:
                        final_status = "completed"
                        transitioned = await _finish_status_update(
                            commit_terminal(
                                self._dao.mark_run_completed(
                                    run_uuid,
                                    expected_reconcile_attempts=lease_token,
                                    expected_resume_seq=resume_seq,
                                    reply=outcome.reply,
                                    files=outcome.files,
                                    **checkpoint,
                                ),
                                final_message_id=outcome.stream_message_id,
                            )
                        )
                    if not transitioned and await _finish_status_update(finish_cancellation()):
                        final_status = "cancelled"
                        transitioned = True
                    if transitioned:
                        if lease_timer is not None:
                            lease_timer.cancel()
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if (current is None or not current.cancelling()) and (
                        await _finish_status_update(finish_cancellation())
                    ):
                        transitioned = True
                        return cancelled_result()
                    if stop.is_set() and (current is None or not current.cancelling()):
                        logger.warning(
                            "Выполнение прервано из-за потери lease: session_id=%s, run_id=%s",
                            session_id,
                            run_uuid,
                        )
                        return {
                            "status": "conflict",
                            "session_id": session_id,
                            "run_id": str(run_uuid),
                        }
                    raise
                finally:
                    stop.set()
                    try:
                        if not logic_task.done():
                            logic_task.cancel()
                            try:
                                await logic_task
                            except asyncio.CancelledError:
                                pass
                            except Exception:
                                logger.exception(
                                    "Ошибка при отмене logic_task. session_id=%s, run_id=%s",
                                    session_id,
                                    run_uuid,
                                )
                    finally:
                        try:
                            await _stop_heartbeat(cancel_watch)
                        finally:
                            try:
                                await _stop_heartbeat(heartbeat_task)
                            finally:
                                if lease_timer is not None:
                                    lease_timer.cancel()
            except Exception:
                if lease_lost or business_succeeded:
                    raise
                try:
                    failed = await _finish_status_update(
                        commit_terminal(
                            self._dao.mark_run_failed(
                                run_uuid,
                                expected_reconcile_attempts=lease_token,
                                expected_resume_seq=resume_seq,
                                error_message=_ERROR_INTERNAL,
                            )
                        )
                    )
                    if not failed and await _finish_status_update(finish_cancellation()):
                        return cancelled_result()
                except Exception:
                    logger.exception(
                        "Failed to mark run as failed after business logic error. "
                        "session_id=%s, run_id=%s",
                        session_id,
                        run_uuid,
                    )
                logger.exception(
                    "Ошибка при выполнении сессии. session_id=%s, run_id=%s",
                    session_id,
                    run_uuid,
                )
                raise

            # Очистка heartbeat могла запросить внешнюю отмену Runner.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise asyncio.CancelledError
            if not transitioned:
                logger.warning(
                    "Transition to '%s' returned False "
                    "(run was not in 'running' state or lease lost). "
                    "session_id=%s, run_id=%s",
                    final_status,
                    session_id,
                    run_uuid,
                )
                return {
                    "status": "conflict",
                    "session_id": session_id,
                    "run_id": str(run_uuid),
                }

        except asyncio.CancelledError:
            if lease_token is None or lease_lost:
                raise
            deadline_expired = (
                job_deadline is not None and asyncio.get_running_loop().time() >= job_deadline
            )
            try:
                if await _finish_status_update(finish_cancellation()):
                    raise asyncio.CancelledError
                if is_last_try or deadline_expired:
                    error_message = (
                        _ERROR_TIMEOUT if deadline_expired else _ERROR_CANCELLED_LAST_TRY
                    )
                    transitioned = await _finish_status_update(
                        commit_terminal(
                            self._dao.mark_run_failed(
                                run_uuid,
                                expected_reconcile_attempts=lease_token,
                                expected_resume_seq=resume_seq,
                                error_message=error_message,
                            )
                        )
                    )
                else:
                    transitioned = await _finish_status_update(
                        self._dao.requeue_running_run(
                            run_uuid,
                            expected_reconcile_attempts=lease_token,
                            expected_resume_seq=resume_seq,
                        )
                    )
                if not transitioned:
                    await _finish_status_update(finish_cancellation())
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception(
                    "Failed to update run status during CancelledError handling. "
                    "session_id=%s, run_id=%s",
                    session_id,
                    run_uuid,
                )
            raise

        logger.info(
            "Выполнение шага сессии завершено (%s): session_id=%s, run_id=%s "
            "(is_resume=%s, resume_seq=%d)",
            final_status,
            session_id,
            run_uuid,
            is_resume,
            resume_seq,
        )
        return {
            "status": final_status,
            "session_id": session_id,
            "run_id": str(run_uuid),
        }
