"""Фоновый Reconciler для восстановления зависших запусков (runs) и защиты от poison pill."""

import asyncio
import logging
from dataclasses import dataclass

from arq.connections import ArqRedis
from arq.constants import result_key_prefix
from redis.exceptions import RedisError

from edu_doc_agent.dao import ReconciledRun, SessionRunDAO
from edu_doc_agent.dao.storage import LocalFileStorage
from edu_doc_agent.job_ids import process_session_job_id
from edu_doc_agent.worker.events import publish_committed_runs

logger = logging.getLogger(__name__)

REDIS_OP_TIMEOUT_SECONDS = 5.0
DEFAULT_BATCH_LIMIT = 100


@dataclass(frozen=True)
class ReconcileReport:
    """Итоги одного прохода Reconciler'а."""

    failed_count: int
    requeued_count: int
    enqueued_count: int
    cancelled_count: int = 0


class RunReconciler:
    """Находит зависшие запуски в PostgreSQL, переводит poison pill в failed
    и повторно ставит восстановимые запуски в очередь ARQ."""

    def __init__(
        self,
        *,
        dao: SessionRunDAO,
        redis: ArqRedis,
        stale_running_seconds: float = 120.0,
        stale_queued_seconds: float = 120.0,
        max_reconcile_attempts: int = 3,
        queue_name: str | None = None,
        batch_limit: int = DEFAULT_BATCH_LIMIT,
        workspace_storage: LocalFileStorage | None = None,
    ) -> None:
        self._dao = dao
        self._redis = redis
        self._stale_running_seconds = stale_running_seconds
        self._stale_queued_seconds = stale_queued_seconds
        self._max_reconcile_attempts = max_reconcile_attempts
        self._queue_name = redis.default_queue_name if queue_name is None else queue_name
        self._batch_limit = batch_limit
        self._workspace_storage = workspace_storage

    async def reconcile(self) -> ReconcileReport:
        """Выполняет один проход реконсиляции."""
        report = await self._reconcile_runs()
        if self._workspace_storage is not None:
            await self._dao.cleanup_retired_graph_workspaces(
                self._workspace_storage, self._batch_limit
            )
        return report

    async def _reconcile_runs(self) -> ReconcileReport:
        cancelled_ids = await self._dao.cancel_stale_running_runs(
            stale_running_seconds=self._stale_running_seconds,
            limit=self._batch_limit,
            storage=self._workspace_storage,
        )
        await publish_committed_runs(self._redis, self._dao, cancelled_ids)
        try:
            async with asyncio.timeout(REDIS_OP_TIMEOUT_SECONDS):
                await self._redis.ping()
        except (RedisError, TimeoutError):
            logger.warning("Пропуск реконсиляции: Redis недоступен")
            return ReconcileReport(0, 0, 0, len(cancelled_ids))

        failed_ids = await self._dao.fail_exhausted_stale_running_runs(
            stale_running_seconds=self._stale_running_seconds,
            max_reconcile_attempts=self._max_reconcile_attempts,
            limit=self._batch_limit,
        )
        await publish_committed_runs(self._redis, self._dao, failed_ids)
        for run_id in failed_ids:
            logger.error(
                "Run переведён в 'failed' (превышен лимит восстановлений %d): run_id=%s",
                self._max_reconcile_attempts,
                run_id,
            )

        reserved_runs = await self._dao.requeue_stale_running_runs(
            stale_running_seconds=self._stale_running_seconds,
            max_reconcile_attempts=self._max_reconcile_attempts,
            limit=self._batch_limit,
        )
        reserved_generations = {
            (run.run_id, run.resume_seq, run.reconcile_attempts) for run in reserved_runs
        }
        requeued_count = len(reserved_runs)
        enqueued_count = 0
        # Доставляем сразу после резервирования: обход queued-страницы может
        # занять весь срок cron. При отмене оставшиеся поколения сохраняют pending.
        for run in reserved_runs:
            try:
                enqueued_count += await self._enqueue_run(run)
            except (RedisError, TimeoutError):
                return ReconcileReport(
                    len(failed_ids), requeued_count, enqueued_count, len(cancelled_ids)
                )

        # Проверяем зависшие 'queued': если джоба ещё в очереди Redis — не трогаем.
        queued_candidates = await self._dao.list_stale_queued_runs(
            stale_queued_seconds=self._stale_queued_seconds,
            limit=self._batch_limit,
        )
        for candidate in queued_candidates:
            generation = (candidate.run_id, candidate.resume_seq, candidate.reconcile_attempts)
            if generation in reserved_generations:
                continue
            job_id = process_session_job_id(
                candidate.run_id,
                resume_seq=candidate.resume_seq,
                reconcile_attempts=candidate.reconcile_attempts,
            )
            try:
                async with asyncio.timeout(REDIS_OP_TIMEOUT_SECONDS):
                    in_queue = await self._redis.zscore(self._queue_name, job_id)
            except (RedisError, TimeoutError):
                logger.warning("Прерывание проверки queued-задач: Redis недоступен")
                break

            if in_queue is not None:
                if candidate.reconcile_pending:
                    await self._dao.confirm_reconcile_enqueue(
                        candidate.run_id,
                        expected_reconcile_attempts=candidate.reconcile_attempts,
                        expected_resume_seq=candidate.resume_seq,
                    )
                await self._dao.mark_queued_run_checked(
                    candidate.run_id,
                    expected_reconcile_attempts=candidate.reconcile_attempts,
                    expected_resume_seq=candidate.resume_seq,
                    expected_last_checked_at=candidate.last_checked_at,
                )
                continue

            if candidate.reconcile_pending:
                # Cron мог завершиться после commit резервирования, но до enqueue.
                # Повторяем доставку того же поколения, не списывая новую попытку.
                run = candidate
            elif candidate.reconcile_attempts >= self._max_reconcile_attempts:
                if await self._dao.fail_stale_queued_run(
                    candidate.run_id,
                    expected_reconcile_attempts=candidate.reconcile_attempts,
                    expected_resume_seq=candidate.resume_seq,
                    expected_last_checked_at=candidate.last_checked_at,
                ):
                    failed_ids.append(candidate.run_id)
                    await publish_committed_runs(self._redis, self._dao, [candidate.run_id])
                    logger.error(
                        "Потерянный queued run переведён в 'failed' (лимит %d): run_id=%s",
                        self._max_reconcile_attempts,
                        candidate.run_id,
                    )
                continue
            else:
                bumped = await self._dao.bump_stale_queued_run(
                    candidate.run_id,
                    expected_reconcile_attempts=candidate.reconcile_attempts,
                    expected_resume_seq=candidate.resume_seq,
                    expected_last_checked_at=candidate.last_checked_at,
                )
                if bumped is None:
                    continue
                run = bumped

            requeued_count += 1
            try:
                enqueued_count += await self._enqueue_run(run)
            except (RedisError, TimeoutError):
                break

        return ReconcileReport(
            failed_count=len(failed_ids),
            requeued_count=requeued_count,
            enqueued_count=enqueued_count,
            cancelled_count=len(cancelled_ids),
        )

    async def _enqueue_run(self, run: ReconciledRun) -> bool:
        """Доставляет одно поколение; при неизвестном исходе оставляет pending."""
        run_id_str = str(run.run_id)
        job_id = process_session_job_id(
            run.run_id, resume_seq=run.resume_seq, reconcile_attempts=run.reconcile_attempts
        )
        is_resume = run.resume_seq > 0
        try:
            async with asyncio.timeout(REDIS_OP_TIMEOUT_SECONDS):
                job = await self._redis.enqueue_job(
                    "process_session_task",
                    session_id=run.session_id,
                    run_id=run_id_str,
                    expected_reconcile_attempts=run.reconcile_attempts,
                    is_resume=is_resume,
                    resume_seq=run.resume_seq,
                    _job_id=job_id,
                    _queue_name=self._queue_name,
                )
        except (RedisError, TimeoutError):
            logger.exception(
                "Redis недоступен при постановке run; поколения сохранены: run_id=%s",
                run_id_str,
            )
            raise
        except Exception:
            logger.exception(
                "Не удалось повторно поставить run в очередь ARQ: session_id=%s, run_id=%s",
                run.session_id,
                run_id_str,
            )
            return False

        if job is None:
            delivered = False
            try:
                async with asyncio.timeout(REDIS_OP_TIMEOUT_SECONDS):
                    in_queue = await self._redis.zscore(self._queue_name, job_id)
                    delivered = in_queue is not None or bool(
                        await self._redis.exists(result_key_prefix + job_id)
                    )
            except (RedisError, TimeoutError):
                pass

            if not delivered:
                logger.warning(
                    "ARQ не подтвердил повторную постановку run "
                    "(возможен конфликт job_id): session_id=%s, run_id=%s",
                    run.session_id,
                    run_id_str,
                )
                return False

        await self._dao.confirm_reconcile_enqueue(
            run.run_id,
            expected_reconcile_attempts=run.reconcile_attempts,
            expected_resume_seq=run.resume_seq,
        )
        logger.info(
            "Run восстановлен или уже присутствует в очереди: "
            "session_id=%s, run_id=%s (попытка %d/%d)",
            run.session_id,
            run_id_str,
            run.reconcile_attempts,
            self._max_reconcile_attempts,
        )
        return True
