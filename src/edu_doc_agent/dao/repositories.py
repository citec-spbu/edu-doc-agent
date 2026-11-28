"""Репозиторий для управления каноническим состоянием Session и Run в PostgreSQL."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import func

from edu_doc_agent.dao.database import async_session_maker
from edu_doc_agent.dao.models import Message, Run, Session

ACTIVE_RUN_CONSTRAINT = "uq_runs_active_session"
_ERROR_RECONCILE_EXHAUSTED = "Исчерпан лимит попыток восстановления задачи."


@dataclass(frozen=True)
class ReconciledRun:
    """Запуск, восстановленный Reconciler'ом для повторной постановки в очередь ARQ."""

    run_id: UUID
    session_id: str
    reconcile_attempts: int
    reconcile_pending: bool = False


class ActiveRunConflictError(Exception):
    """В рамках данной сессии уже существует активный запуск (run)."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(f"Active run already exists for session '{session_id}'")


def _is_active_run_conflict(exc: IntegrityError) -> bool:
    """Проверяет, что IntegrityError вызван именно индексом uq_runs_active_session."""
    orig = exc.orig
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None)
    return constraint_name == ACTIVE_RUN_CONSTRAINT


class SessionRunDAO:
    """Короткоживущие операции БД для жизненного цикла сессий и запусков.

    Каждый метод открывает собственную AsyncSession и фиксирует транзакцию,
    чтобы соединения из пула не удерживались на время работы ARQ или графа.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = async_session_maker,
    ) -> None:
        self._session_factory = session_factory

    async def create_queued_run(
        self,
        session_id: str,
        run_id: UUID | None = None,
        *,
        input_message: str = "",
        action: str | None = None,
    ) -> Run:
        """Конкурентно-безопасно гарантирует существование Session и создаёт Run в 'queued'.

        При непустом input_message в той же транзакции записывает исходное сообщение
        пользователя (role='user', sequence=0).
        Бросает ActiveRunConflictError, если в сессии уже есть активный Run.
        """
        actual_run_id = run_id or uuid4()
        async with self._session_factory() as db:
            stmt = (
                pg_insert(Session)
                .values(id=session_id, status="active")
                .on_conflict_do_nothing(index_elements=[Session.id])
            )
            await db.execute(stmt)

            run = Run(
                id=actual_run_id,
                session_id=session_id,
                status="queued",
                input_message=input_message,
                action=action,
            )
            db.add(run)

            try:
                # Проверяем uq_runs_active_session и FK до вставки сообщения.
                await db.flush()
                if input_message:
                    db.add(
                        Message(
                            session_id=session_id,
                            run_id=actual_run_id,
                            role="user",
                            content=input_message,
                            sequence=0,
                        )
                    )
                await db.commit()
            except IntegrityError as exc:
                await db.rollback()
                if _is_active_run_conflict(exc):
                    raise ActiveRunConflictError(session_id) from exc
                raise

            return run

    async def mark_failed_if_queued(
        self,
        run_id: UUID,
        *,
        error_message: str | None = None,
    ) -> bool:
        """Компенсация при сбое постановки в Redis:
        переводит в 'failed' только исходное поколение, ещё находящееся в 'queued'.
        """
        values: dict[str, object] = {"status": "failed", "updated_at": func.clock_timestamp()}
        if error_message is not None:
            values["error_message"] = error_message

        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(Run.id == run_id, Run.status == "queued", Run.reconcile_attempts == 0)
                .values(**values)
                .returning(Run.id)
            )
            result = await db.execute(stmt)
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def claim_run_for_execution(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int = 0,
    ) -> int | None:
        """Атомарный переход 'queued' -> 'running'.

        Возвращает захваченное поколение (reconcile_attempts) как fencing token,
        или None, если Run уже не в 'queued' или поколение задачи устарело.
        Задачи без явно переданного поколения относятся к исходному поколению 0.
        """
        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                )
                .values(
                    status="running",
                    # Старт job сам подтверждает доставку, даже если cron отменён
                    # между enqueue и записью подтверждения в PostgreSQL.
                    reconcile_pending=False,
                    last_heartbeat_at=func.clock_timestamp(),
                    updated_at=func.clock_timestamp(),
                )
                .returning(Run.reconcile_attempts)
            )
            result = await db.execute(stmt)
            await db.commit()
            return result.scalar_one_or_none()

    async def touch_heartbeat(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int | None = None,
    ) -> bool:
        """Обновляет last_heartbeat_at для 'running' (с проверкой fencing token, если задан)."""
        conditions = [Run.id == run_id, Run.status == "running"]
        if expected_reconcile_attempts is not None:
            conditions.append(Run.reconcile_attempts == expected_reconcile_attempts)

        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(*conditions)
                .values(last_heartbeat_at=func.clock_timestamp(), updated_at=Run.updated_at)
                .returning(Run.id)
            )
            result = await db.execute(stmt)
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def mark_run_completed(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int | None = None,
    ) -> bool:
        """Переводит 'running' -> 'completed' (с проверкой fencing token, если задан)."""
        conditions = [Run.id == run_id, Run.status == "running"]
        if expected_reconcile_attempts is not None:
            conditions.append(Run.reconcile_attempts == expected_reconcile_attempts)

        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(*conditions)
                .values(status="completed", updated_at=func.clock_timestamp())
                .returning(Run.id)
            )
            result = await db.execute(stmt)
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def mark_run_failed(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int | None = None,
        error_message: str | None = None,
    ) -> bool:
        """Переводит активный Run ('queued' или 'running') в 'failed'."""
        conditions = [Run.id == run_id, Run.status.in_(("queued", "running"))]
        if expected_reconcile_attempts is not None:
            conditions.append(Run.reconcile_attempts == expected_reconcile_attempts)

        values: dict[str, object] = {"status": "failed", "updated_at": func.clock_timestamp()}
        if error_message is not None:
            values["error_message"] = error_message

        async with self._session_factory() as db:
            stmt = update(Run).where(*conditions).values(**values).returning(Run.id)
            result = await db.execute(stmt)
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def requeue_running_run(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int | None = None,
    ) -> bool:
        """Возвращает 'running' -> 'queued' при штатной отмене задачи воркера."""
        conditions = [Run.id == run_id, Run.status == "running"]
        if expected_reconcile_attempts is not None:
            conditions.append(Run.reconcile_attempts == expected_reconcile_attempts)

        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(*conditions)
                .values(
                    status="queued", updated_at=func.clock_timestamp(), last_queue_check_at=None
                )
                .returning(Run.id)
            )
            result = await db.execute(stmt)
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def fail_exhausted_stale_running_runs(
        self,
        *,
        stale_running_seconds: float,
        max_reconcile_attempts: int,
        limit: int = 100,
        error_message: str = _ERROR_RECONCILE_EXHAUSTED,
    ) -> list[UUID]:
        """Переводит зависшие 'running', достигшие лимита восстановлений, в 'failed'."""
        cutoff = func.clock_timestamp() - timedelta(seconds=stale_running_seconds)
        target_ids = (
            select(Run.id)
            .where(
                Run.status == "running",
                func.coalesce(Run.last_heartbeat_at, Run.updated_at) < cutoff,
                Run.reconcile_attempts >= max_reconcile_attempts,
            )
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(Run.id.in_(target_ids), Run.status == "running")
                .values(
                    status="failed", error_message=error_message, updated_at=func.clock_timestamp()
                )
                .returning(Run.id)
            )
            result = await db.execute(stmt)
            await db.commit()
            return list(result.scalars().all())

    async def requeue_stale_running_runs(
        self,
        *,
        stale_running_seconds: float,
        max_reconcile_attempts: int,
        limit: int = 100,
    ) -> list[ReconciledRun]:
        """Резервирует новое поколение для зависших 'running', ожидающее доставки."""
        cutoff = func.clock_timestamp() - timedelta(seconds=stale_running_seconds)
        target_ids = (
            select(Run.id)
            .where(
                Run.status == "running",
                func.coalesce(Run.last_heartbeat_at, Run.updated_at) < cutoff,
                Run.reconcile_attempts < max_reconcile_attempts,
            )
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(Run.id.in_(target_ids), Run.status == "running")
                .values(
                    status="queued",
                    reconcile_attempts=Run.reconcile_attempts + 1,
                    reconcile_pending=True,
                    updated_at=func.clock_timestamp(),
                    last_queue_check_at=None,
                )
                .returning(Run.id, Run.session_id, Run.reconcile_attempts, Run.reconcile_pending)
            )
            result = await db.execute(stmt)
            await db.commit()
            return [
                ReconciledRun(
                    run_id=row.id,
                    session_id=row.session_id,
                    reconcile_attempts=row.reconcile_attempts,
                    reconcile_pending=row.reconcile_pending,
                )
                for row in result.all()
            ]

    async def list_stale_queued_runs(
        self,
        *,
        stale_queued_seconds: float,
        limit: int = 100,
    ) -> list[ReconciledRun]:
        """Возвращает самых давно не проверявшихся 'queued', старше порога.

        После проверки job last_queue_check_at сдвигает её в конец обхода,
        сохраняя updated_at как время перехода в статус.
        """
        cutoff = func.clock_timestamp() - timedelta(seconds=stale_queued_seconds)
        last_checked = func.coalesce(Run.last_queue_check_at, Run.updated_at)
        async with self._session_factory() as db:
            stmt = (
                select(Run.id, Run.session_id, Run.reconcile_attempts, Run.reconcile_pending)
                .where(
                    Run.status == "queued",
                    last_checked < cutoff,
                )
                .order_by(last_checked, Run.id)
                .limit(limit)
            )
            result = await db.execute(stmt)
            return [
                ReconciledRun(
                    run_id=row.id,
                    session_id=row.session_id,
                    reconcile_attempts=row.reconcile_attempts,
                    reconcile_pending=row.reconcile_pending,
                )
                for row in result.all()
            ]

    async def fail_stale_queued_run(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
        error_message: str = _ERROR_RECONCILE_EXHAUSTED,
    ) -> bool:
        """Атомарно переводит потерянный 'queued' run в 'failed' (poison pill)."""
        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.reconcile_pending.is_(False),
                )
                .values(
                    status="failed", error_message=error_message, updated_at=func.clock_timestamp()
                )
                .returning(Run.id)
            )
            result = await db.execute(stmt)
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def bump_stale_queued_run(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
    ) -> ReconciledRun | None:
        """Резервирует новое поколение потерянного 'queued', если нет ожидающей доставки."""
        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.reconcile_pending.is_(False),
                )
                .values(
                    reconcile_attempts=Run.reconcile_attempts + 1,
                    reconcile_pending=True,
                    updated_at=Run.updated_at,
                    last_queue_check_at=func.clock_timestamp(),
                )
                .returning(Run.id, Run.session_id, Run.reconcile_attempts, Run.reconcile_pending)
            )
            result = await db.execute(stmt)
            await db.commit()
            row = result.one_or_none()
            if row is None:
                return None
            return ReconciledRun(
                run_id=row.id,
                session_id=row.session_id,
                reconcile_attempts=row.reconcile_attempts,
                reconcile_pending=row.reconcile_pending,
            )

    async def confirm_reconcile_enqueue(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
    ) -> bool:
        """Подтверждает доставку поколения; повторное подтверждение безопасно."""
        async with self._session_factory() as db:
            result = await db.execute(
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.reconcile_pending.is_(True),
                )
                .values(reconcile_pending=False, updated_at=Run.updated_at)
                .returning(Run.id)
            )
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def mark_queued_run_checked(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
    ) -> bool:
        """Переносит проверенный queued run в конец обхода, не меняя поколение."""
        async with self._session_factory() as db:
            result = await db.execute(
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                )
                .values(last_queue_check_at=func.clock_timestamp(), updated_at=Run.updated_at)
                .returning(Run.id)
            )
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def get_run(self, session_id: str, run_id: UUID) -> Run | None:
        """Читает Run строго по паре (session_id, run_id)."""
        async with self._session_factory() as db:
            stmt = select(Run).where(Run.id == run_id, Run.session_id == session_id)
            result = await db.execute(stmt)
            return result.scalar_one_or_none()
