"""Репозиторий для управления каноническим состоянием Session и Run в PostgreSQL."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import case, delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import func

from edu_doc_agent.dao.chat_state import (
    SessionUnavailableError,
    SubmissionConflictError,
    get_submission,
    lock_session,
)
from edu_doc_agent.dao.database import async_session_maker
from edu_doc_agent.dao.graph_workspaces import copy_workspace, delete_workspace, graph_thread_id
from edu_doc_agent.dao.models import Document, Message, Run, Session
from edu_doc_agent.dao.storage import LocalFileStorage

ACTIVE_RUN_CONSTRAINT = "uq_runs_active_session"
ACTIVE_RUN_STATUSES = ("queued", "running", "waiting_for_input")
_ERROR_RECONCILE_EXHAUSTED = "Исчерпан лимит попыток восстановления задачи."
_UNSET = object()


def _running_step(run_id: UUID, resume_seq: int, generation: int):
    return (
        Run.id == run_id,
        Run.status == "running",
        Run.resume_seq == resume_seq,
        Run.reconcile_attempts == generation,
    )


def _retire_active_workspace():
    # Запоминаем точный ID в той же транзакции, которая отзывает право записи.
    return {
        "retired_graph_thread_ids": case(
            (
                Run.active_graph_thread_id.is_not(None),
                func.array_append(Run.retired_graph_thread_ids, Run.active_graph_thread_id),
            ),
            else_=Run.retired_graph_thread_ids,
        ),
        "active_graph_thread_id": None,
    }


@dataclass(frozen=True)
class ReconciledRun:
    """Запуск, восстановленный Reconciler'ом для повторной постановки в очередь ARQ."""

    run_id: UUID
    session_id: str
    reconcile_attempts: int
    reconcile_pending: bool = False
    resume_seq: int = 0
    last_checked_at: datetime | None = None


@dataclass(frozen=True)
class ResumedRun:
    """Результат атомарного возобновления waiting_for_input -> queued."""

    run: Run
    previous_pending_question: dict[str, Any]


class InvalidRunStateError(Exception):
    """Запуск находится в статусе, не допускающем запрошенный переход."""

    def __init__(self, current_status: str) -> None:
        self.current_status = current_status
        super().__init__(f"Invalid run status for operation: '{current_status}'")


class PendingQuestionMismatchError(Exception):
    """Идентификатор ответа не совпадает с текущим вопросом запуска."""


@dataclass(frozen=True)
class SessionSummary:
    """Агрегированная строка сессии для листинга без N+1."""

    session_id: str
    status: str
    title: str | None
    description: str | None
    created_at: datetime
    updated_at: datetime
    last_run_status: str | None
    documents_count: int
    last_message_at: datetime | None = None
    pinned: bool = False


@dataclass(frozen=True)
class SessionSnapshot:
    """Полный консистентный снимок сессии из одной REPEATABLE READ транзакции."""

    session: Session
    updated_at: datetime
    active_run: Run | None
    last_run: Run | None
    messages: list[Message]
    documents: list[Document]


class ActiveRunConflictError(Exception):
    """В рамках данной сессии уже существует активный запуск (run)."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(f"Active run already exists for session '{session_id}'")


class SessionAlreadyExistsError(Exception):
    """Сессия с указанным идентификатором уже существует."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(f"Session '{session_id}' already exists")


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
            await lock_session(db, session_id, create=True)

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

    async def create_queued_run_for_message(
        self, session_id: str, message_id: UUID, *, action: str | None = None
    ) -> tuple[Run, bool]:
        """Привязывает запуск к сохранённому тексту; повтор возвращает тот же запуск."""
        async with self._session_factory() as db:
            await lock_session(db, session_id)
            message = await get_submission(db, session_id, message_id)
            if message.run_id is not None:
                run = await db.get(Run, message.run_id)
                if run is None:
                    raise RuntimeError("Submission references a missing run")
                if run.action != action:
                    raise SubmissionConflictError("Run action conflicts with an earlier request")
                return run, False
            if not message.content.strip():
                raise SubmissionConflictError("A submission without text cannot start a run")
            has_uploaded_document = False
            for attachment in message.attachments:
                for item in attachment["items"]:
                    if item["status"] == "uploaded":
                        has_uploaded_document = True
                        continue
                    if attachment["kind"] == "zip" and item["status"] == "skipped":
                        continue
                    raise SubmissionConflictError("Some attachments are not uploaded")
            if message.attachments and not has_uploaded_document:
                raise SubmissionConflictError("No document has been uploaded for this submission")

            run = Run(
                id=uuid4(),
                session_id=session_id,
                status="queued",
                input_message=message.content,
                action=action,
            )
            db.add(run)
            try:
                await db.flush()
                message.run_id = run.id
                await db.commit()
            except IntegrityError as exc:
                await db.rollback()
                if _is_active_run_conflict(exc):
                    raise ActiveRunConflictError(session_id) from exc
                raise
            return run, True

    async def mark_failed_if_queued(
        self,
        run_id: UUID,
        *,
        error_message: str | None = None,
    ) -> bool:
        """Компенсация при сбое постановки в Redis:
        переводит в 'failed' только исходную задачу, которую worker ещё не захватил.
        """
        values: dict[str, object] = {"status": "failed", "updated_at": func.clock_timestamp()}
        if error_message is not None:
            values["error_message"] = error_message

        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == 0,
                    Run.resume_seq == 0,
                    Run.last_heartbeat_at.is_(None),
                )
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
        expected_resume_seq: int = 0,
    ) -> int | None:
        """Атомарный переход 'queued' -> 'running'.

        Возвращает reconcile_attempts захваченного поколения или None, если
        статус, reconcile_attempts или resume_seq больше не соответствуют задаче.
        Задачи без явно переданных счётчиков относятся к исходному шагу.
        """
        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.resume_seq == expected_resume_seq,
                )
                .values(
                    status="running",
                    stream_attempt=Run.stream_attempt + 1,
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
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
    ) -> bool:
        """Обновляет last_heartbeat_at для захваченного шага в 'running'."""
        conditions = (
            Run.id == run_id,
            Run.status == "running",
            Run.reconcile_attempts == expected_reconcile_attempts,
            Run.resume_seq == expected_resume_seq,
        )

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

    @staticmethod
    async def _register_output_files(
        db: AsyncSession,
        *,
        session_id: str,
        run_id: UUID,
        files: Sequence[Any],
    ) -> None:
        from edu_doc_agent.dao.documents import DocumentDAO

        for file_spec in files:
            await DocumentDAO.register_output_document_in_session(
                db,
                session_id=session_id,
                run_id=run_id,
                filename=file_spec.filename,
                content_type=file_spec.content_type,
                size_bytes=file_spec.size_bytes,
                storage_key=file_spec.storage_key,
                kind=file_spec.kind,
                doc_id=file_spec.doc_id,
                doc_type=file_spec.doc_type,
                derived_from=file_spec.derived_from,
                lock_session=False,
            )

    @staticmethod
    async def _lock_session_for_run(
        db: AsyncSession,
        run_id: UUID,
        *,
        exclusive: bool,
    ) -> None:
        """Блокирует Session до UPDATE runs, сохраняя порядок Session -> Run -> Document/Message."""
        run_session_id = await db.scalar(select(Run.session_id).where(Run.id == run_id))
        if run_session_id is None:
            return
        stmt = select(Session.id).where(Session.id == run_session_id)
        if exclusive:
            stmt = stmt.with_for_update()
        else:
            stmt = stmt.with_for_update(read=True, key_share=True)
        await db.execute(stmt)

    @staticmethod
    async def _insert_assistant_message(
        db: AsyncSession,
        *,
        session_id: str,
        run_id: UUID,
        content: str,
        sequence: int,
    ) -> None:
        stmt = (
            pg_insert(Message)
            .values(
                id=uuid4(),
                session_id=session_id,
                run_id=run_id,
                role="assistant",
                content=content,
                sequence=sequence,
            )
            .on_conflict_do_nothing(index_elements=[Message.run_id, Message.role, Message.sequence])
        )
        await db.execute(stmt)

    async def mark_run_waiting_for_input(
        self,
        run_id: UUID,
        *,
        pending_question: dict[str, Any],
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
        files: Sequence[Any] = (),
        graph_thread_id: str | None = None,
    ) -> bool:
        """В одной короткой транзакции переводит 'running' -> 'waiting_for_input',
        сохраняет текст вопроса в messages (role='assistant', sequence=resume_seq)
        и регистрирует выходные файлы, созданные до паузы.

        Слот uq_runs_active_session остаётся занятым.
        """
        conditions = (
            Run.id == run_id,
            Run.status == "running",
            Run.cancel_requested_at.is_(None),
            Run.reconcile_attempts == expected_reconcile_attempts,
            Run.resume_seq == expected_resume_seq,
        )
        raw_question = pending_question.get("question")
        question_text = raw_question if isinstance(raw_question, str) and raw_question else None

        async with self._session_factory() as db:
            if files or question_text is not None:
                await self._lock_session_for_run(db, run_id, exclusive=bool(files))

            stmt = (
                update(Run)
                .where(*conditions)
                .values(
                    status="waiting_for_input",
                    pending_question={**pending_question, "question_id": str(uuid4())},
                    graph_thread_id=graph_thread_id,
                    active_graph_thread_id=None,
                    updated_at=func.clock_timestamp(),
                )
                .returning(Run.session_id, Run.resume_seq)
            )
            row = (await db.execute(stmt)).one_or_none()
            if row is None:
                await db.rollback()
                return False

            if question_text is not None:
                await self._insert_assistant_message(
                    db,
                    session_id=row.session_id,
                    run_id=run_id,
                    content=question_text,
                    sequence=row.resume_seq,
                )

            if files:
                await self._register_output_files(
                    db,
                    session_id=row.session_id,
                    run_id=run_id,
                    files=files,
                )

            await db.commit()
            return True

    async def mark_run_completed(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
        reply: str | None = None,
        files: Sequence[Any] = (),
        graph_thread_id: str | None = None,
    ) -> bool:
        """В одной короткой транзакции переводит 'running' -> 'completed',
        сохраняет reply в messages и регистрирует выходные файлы в documents.
        """
        conditions = (
            Run.id == run_id,
            Run.status == "running",
            Run.cancel_requested_at.is_(None),
            Run.reconcile_attempts == expected_reconcile_attempts,
            Run.resume_seq == expected_resume_seq,
        )

        async with self._session_factory() as db:
            if files or reply is not None:
                await self._lock_session_for_run(db, run_id, exclusive=bool(files))

            stmt = (
                update(Run)
                .where(*conditions)
                .values(
                    status="completed",
                    pending_question=None,
                    graph_thread_id=graph_thread_id,
                    active_graph_thread_id=None,
                    updated_at=func.clock_timestamp(),
                )
                .returning(Run.session_id, Run.resume_seq)
            )
            row = (await db.execute(stmt)).one_or_none()
            if row is None:
                await db.rollback()
                return False

            if reply is not None:
                await self._insert_assistant_message(
                    db,
                    session_id=row.session_id,
                    run_id=run_id,
                    content=reply,
                    sequence=row.resume_seq,
                )

            if files:
                await self._register_output_files(
                    db,
                    session_id=row.session_id,
                    run_id=run_id,
                    files=files,
                )

            await db.commit()
            return True

    async def resume_waiting_run(
        self,
        session_id: str,
        run_id: UUID,
        *,
        question_id: UUID,
        answer: str,
    ) -> ResumedRun | None:
        """Атомарно переводит 'waiting_for_input' -> 'queued' и сохраняет ответ пользователя.

        Возвращает None, если run не найден в рамках session_id.
        Бросает InvalidRunStateError, если статус != 'waiting_for_input'.
        Бросает PendingQuestionMismatchError, если ответ относится к другому вопросу.
        """
        async with self._session_factory() as db:
            try:
                await lock_session(db, session_id)
            except SessionUnavailableError:
                return None
            run = await db.scalar(
                select(Run).where(Run.id == run_id, Run.session_id == session_id).with_for_update()
            )
            if run is None:
                return None
            if run.status != "waiting_for_input":
                raise InvalidRunStateError(run.status)

            previous_question = run.pending_question_with_id
            if previous_question is None or previous_question["question_id"] != str(question_id):
                raise PendingQuestionMismatchError
            new_resume_seq = run.resume_seq + 1

            msg_stmt = (
                pg_insert(Message)
                .values(
                    id=uuid4(),
                    session_id=session_id,
                    run_id=run_id,
                    role="user",
                    content=answer,
                    sequence=new_resume_seq,
                )
                .on_conflict_do_update(
                    index_elements=[Message.run_id, Message.role, Message.sequence],
                    set_={"content": answer},
                )
            )
            await db.execute(msg_stmt)

            updated = (
                await db.execute(
                    update(Run)
                    .where(Run.id == run_id)
                    .values(
                        status="queued",
                        resume_seq=new_resume_seq,
                        pending_question=None,
                        reconcile_pending=False,
                        last_queue_check_at=None,
                        last_heartbeat_at=None,
                        updated_at=func.clock_timestamp(),
                    )
                    .returning(Run)
                )
            ).scalar_one()
            await db.commit()
            return ResumedRun(run=updated, previous_pending_question=previous_question)

    async def compensate_failed_resume(
        self,
        run_id: UUID,
        *,
        expected_resume_seq: int,
        expected_reconcile_attempts: int,
        pending_question: dict[str, Any],
    ) -> bool:
        """Откатывает 'queued' обратно в 'waiting_for_input' после сбоя постановки resume-job.

        Срабатывает до первого захвата воркером, пока статус 'queued', а resume_seq
        и reconcile_attempts не изменились. Удаляет ответ не принятой воркером задачи.
        resume_seq не уменьшается, чтобы повторный /reply получил свежий _job_id в ARQ.
        """
        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.resume_seq == expected_resume_seq,
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.last_heartbeat_at.is_(None),
                )
                .values(
                    status="waiting_for_input",
                    pending_question=pending_question,
                    updated_at=func.clock_timestamp(),
                )
                .returning(Run.id)
            )
            reverted = (await db.execute(stmt)).scalar_one_or_none()
            if reverted is None:
                await db.rollback()
                return False

            await db.execute(
                delete(Message).where(
                    Message.run_id == run_id,
                    Message.role == "user",
                    Message.sequence == expected_resume_seq,
                )
            )
            await db.commit()
            return True

    async def cancel_run(self, session_id: str, run_id: UUID) -> Run | None:
        """Фиксирует запрос отмены или сразу освобождает слот неисполняемого запуска."""
        async with self._session_factory() as db:
            try:
                await lock_session(db, session_id)
            except SessionUnavailableError:
                return None
            run = await db.scalar(
                select(Run).where(Run.id == run_id, Run.session_id == session_id).with_for_update()
            )
            if run is None:
                return None
            if run.cancel_requested_at is not None or run.status not in ACTIVE_RUN_STATUSES:
                return run

            values: dict[str, Any] = {
                "cancel_requested_at": func.clock_timestamp(),
                "updated_at": func.clock_timestamp(),
            }
            if run.status != "running":
                values.update(status="cancelled", pending_question=None, reconcile_pending=False)

            updated = (
                await db.execute(
                    update(Run).where(Run.id == run_id).values(**values).returning(Run)
                )
            ).scalar_one()
            await db.commit()
            return updated

    async def cancellation_pending(self, run_id: UUID, resume_seq: int, generation: int) -> bool:
        async with self._session_factory() as db:
            return bool(
                await db.scalar(
                    select(Run.cancel_requested_at.is_not(None)).where(
                        *_running_step(run_id, resume_seq, generation)
                    )
                )
            )

    async def prepare_graph_step(
        self, run_id: UUID, resume_seq: int, generation: int
    ) -> str | None:
        """Создаёт рабочую копию состояния, пока шаг принадлежит этому исполнителю."""
        async with self._session_factory() as db:
            run = await db.scalar(
                select(Run)
                .where(
                    *_running_step(run_id, resume_seq, generation),
                    Run.cancel_requested_at.is_(None),
                )
                .with_for_update()
            )
            if run is None:
                return None
            target = graph_thread_id(run_id, resume_seq, generation)
            if run.active_graph_thread_id == target:
                return target
            source = (
                run.graph_thread_id
                if resume_seq
                else await db.scalar(
                    select(Run.graph_thread_id)
                    .where(
                        Run.session_id == run.session_id,
                        Run.status == "completed",
                        Run.graph_thread_id.is_not(None),
                    )
                    .order_by(Run.updated_at.desc(), Run.id.desc())
                    .limit(1)
                )
            )
            await copy_workspace(db, source or run.session_id, target)
            await db.execute(
                update(Run)
                .where(Run.id == run_id)
                .values(
                    active_graph_thread_id=target,
                    updated_at=Run.updated_at,
                )
            )
            await db.commit()
            return target

    @asynccontextmanager
    async def guard_graph_write(
        self, run_id: UUID, resume_seq: int, generation: int, *, attempt: int | None = None
    ) -> AsyncIterator[bool]:
        """Удерживает блокировку до окончания записи, чтобы очистка её не обогнала."""
        async with self._session_factory() as db:
            conditions = () if attempt is None else (Run.stream_attempt == attempt,)
            authorized = await db.scalar(
                select(Run.id)
                .where(
                    *_running_step(run_id, resume_seq, generation),
                    Run.cancel_requested_at.is_(None),
                    Run.active_graph_thread_id == graph_thread_id(run_id, resume_seq, generation),
                    *conditions,
                )
                .with_for_update(read=True)
            )
            yield authorized is not None

    @staticmethod
    async def _finalize_cancellations(
        db: AsyncSession, runs: Sequence[Run], storage: LocalFileStorage | None
    ) -> None:
        for run in runs:
            if run.active_graph_thread_id is not None:
                await delete_workspace(db, run.active_graph_thread_id, storage)
            run.status = "cancelled"
            run.pending_question = None
            run.reconcile_pending = False
            run.active_graph_thread_id = None
            run.updated_at = func.clock_timestamp()
        await db.commit()

    async def cleanup_retired_graph_workspaces(self, storage: LocalFileStorage, limit: int) -> None:
        errors: list[Exception] = []
        async with self._session_factory() as db:
            async with db.begin():
                started_at = await db.scalar(select(func.clock_timestamp()))
            priority = func.coalesce(Run.last_workspace_cleanup_attempt_at, Run.created_at)
            next_run = (
                select(Run.id, Run.retired_graph_thread_ids)
                .where(Run.retired_graph_thread_ids.is_not(None), priority < started_at)
                .order_by(priority, Run.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            for _ in range(limit):
                async with db.begin():
                    run = (await db.execute(next_run)).one_or_none()
                    if run is None:
                        break
                    try:
                        # При сбое откатываем удаление, сохраняя блокировку строки для записи
                        # времени попытки. Следующий проход начнёт с тех, кто ждёт дольше.
                        async with db.begin_nested():
                            for thread_id in run.retired_graph_thread_ids:
                                await delete_workspace(db, thread_id, storage)
                    except Exception as exc:
                        await db.execute(
                            update(Run)
                            .where(Run.id == run.id)
                            .values(
                                last_workspace_cleanup_attempt_at=func.clock_timestamp(),
                                updated_at=Run.updated_at,
                            )
                        )
                        exc.add_note(f"Workspace cleanup failed for run {run.id}")
                        errors.append(exc)
                        continue
                    await db.execute(
                        update(Run)
                        .where(Run.id == run.id)
                        .values(
                            retired_graph_thread_ids=None,
                            last_workspace_cleanup_attempt_at=None,
                            updated_at=Run.updated_at,
                        )
                    )
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Workspace cleanup failures", errors)

    async def finish_requested_cancellation(
        self,
        run_id: UUID,
        resume_seq: int,
        generation: int,
        *,
        storage: LocalFileStorage | None = None,
    ) -> bool:
        async with self._session_factory() as db:
            run = await db.scalar(
                select(Run)
                .where(
                    *_running_step(run_id, resume_seq, generation),
                    Run.cancel_requested_at.is_not(None),
                )
                .with_for_update()
            )
            if run is None:
                return False
            await self._finalize_cancellations(db, [run], storage)
            return True

    async def cancel_stale_running_runs(
        self, *, stale_running_seconds: float, limit: int, storage: LocalFileStorage | None = None
    ) -> list[UUID]:
        cutoff = func.clock_timestamp() - timedelta(seconds=stale_running_seconds)
        async with self._session_factory() as db:
            runs = (
                await db.scalars(
                    select(Run)
                    .where(
                        Run.status == "running",
                        Run.cancel_requested_at.is_not(None),
                        func.coalesce(Run.last_heartbeat_at, Run.updated_at) < cutoff,
                    )
                    .order_by(Run.last_heartbeat_at, Run.id)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            ids = [run.id for run in runs]
            await self._finalize_cancellations(db, runs, storage)
            return ids

    async def mark_run_failed(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
        error_message: str | None = None,
    ) -> bool:
        """Переводит захваченный worker'ом Run из 'running' в 'failed'."""
        conditions = (
            Run.id == run_id,
            Run.status == "running",
            Run.cancel_requested_at.is_(None),
            Run.reconcile_attempts == expected_reconcile_attempts,
            Run.resume_seq == expected_resume_seq,
        )

        values: dict[str, object] = {
            "status": "failed",
            "updated_at": func.clock_timestamp(),
            **_retire_active_workspace(),
        }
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
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
    ) -> bool:
        """Возвращает 'running' -> 'queued' при штатной отмене задачи воркера."""
        conditions = (
            Run.id == run_id,
            Run.status == "running",
            Run.cancel_requested_at.is_(None),
            Run.reconcile_attempts == expected_reconcile_attempts,
            Run.resume_seq == expected_resume_seq,
        )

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
                Run.cancel_requested_at.is_(None),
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
                    status="failed",
                    error_message=error_message,
                    updated_at=func.clock_timestamp(),
                    **_retire_active_workspace(),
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
                Run.cancel_requested_at.is_(None),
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
                    **_retire_active_workspace(),
                )
                .returning(
                    Run.id,
                    Run.session_id,
                    Run.reconcile_attempts,
                    Run.reconcile_pending,
                    Run.resume_seq,
                )
            )
            result = await db.execute(stmt)
            await db.commit()
            return [
                ReconciledRun(
                    run_id=row.id,
                    session_id=row.session_id,
                    reconcile_attempts=row.reconcile_attempts,
                    reconcile_pending=row.reconcile_pending,
                    resume_seq=row.resume_seq,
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
        сохраняя updated_at как время перехода в статус. Снимок last_checked_at
        перестаёт совпадать после повторного перехода в 'queued' или новой проверки.
        """
        cutoff = func.clock_timestamp() - timedelta(seconds=stale_queued_seconds)
        last_checked = func.coalesce(Run.last_queue_check_at, Run.updated_at)
        async with self._session_factory() as db:
            stmt = (
                select(
                    Run.id,
                    Run.session_id,
                    Run.reconcile_attempts,
                    Run.reconcile_pending,
                    Run.resume_seq,
                    last_checked.label("last_checked_at"),
                )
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
                    resume_seq=row.resume_seq,
                    last_checked_at=row.last_checked_at,
                )
                for row in result.all()
            ]

    async def fail_stale_queued_run(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
        expected_resume_seq: int = 0,
        expected_last_checked_at: datetime | None = None,
        error_message: str = _ERROR_RECONCILE_EXHAUSTED,
    ) -> bool:
        """Атомарно переводит потерянный 'queued' run в 'failed' (poison pill)."""
        conditions = []
        if expected_last_checked_at is not None:
            conditions.append(
                func.coalesce(Run.last_queue_check_at, Run.updated_at) == expected_last_checked_at
            )

        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.resume_seq == expected_resume_seq,
                    *conditions,
                    Run.reconcile_pending.is_(False),
                )
                .values(
                    status="failed",
                    error_message=error_message,
                    updated_at=func.clock_timestamp(),
                    **_retire_active_workspace(),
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
        expected_resume_seq: int = 0,
        expected_last_checked_at: datetime | None = None,
    ) -> ReconciledRun | None:
        """Резервирует новое поколение потерянного 'queued', если нет ожидающей доставки."""
        conditions = []
        if expected_last_checked_at is not None:
            conditions.append(
                func.coalesce(Run.last_queue_check_at, Run.updated_at) == expected_last_checked_at
            )

        async with self._session_factory() as db:
            stmt = (
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.resume_seq == expected_resume_seq,
                    *conditions,
                    Run.reconcile_pending.is_(False),
                )
                .values(
                    reconcile_attempts=Run.reconcile_attempts + 1,
                    reconcile_pending=True,
                    updated_at=Run.updated_at,
                    last_queue_check_at=func.clock_timestamp(),
                    **_retire_active_workspace(),
                )
                .returning(
                    Run.id,
                    Run.session_id,
                    Run.reconcile_attempts,
                    Run.reconcile_pending,
                    Run.resume_seq,
                )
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
                resume_seq=row.resume_seq,
            )

    async def confirm_reconcile_enqueue(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
        expected_resume_seq: int = 0,
    ) -> bool:
        """Подтверждает доставку поколения; повторное подтверждение безопасно."""
        async with self._session_factory() as db:
            result = await db.execute(
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.resume_seq == expected_resume_seq,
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
        expected_resume_seq: int = 0,
        expected_last_checked_at: datetime | None = None,
    ) -> bool:
        """Переносит проверенный queued run в конец обхода, не меняя поколение."""
        conditions = []
        if expected_last_checked_at is not None:
            conditions.append(
                func.coalesce(Run.last_queue_check_at, Run.updated_at) == expected_last_checked_at
            )

        async with self._session_factory() as db:
            result = await db.execute(
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.status == "queued",
                    Run.reconcile_attempts == expected_reconcile_attempts,
                    Run.resume_seq == expected_resume_seq,
                    *conditions,
                )
                .values(last_queue_check_at=func.clock_timestamp(), updated_at=Run.updated_at)
                .returning(Run.id)
            )
            await db.commit()
            return result.scalar_one_or_none() is not None

    async def get_terminal_runs(self, run_ids: Sequence[UUID]) -> list[Run]:
        """Читает зафиксированные исходы для публикации после завершения транзакции."""
        async with self._session_factory() as db:
            result = await db.scalars(
                select(Run).where(
                    Run.id.in_(run_ids),
                    Run.status.in_(("completed", "waiting_for_input", "failed", "cancelled")),
                )
            )
            return list(result)

    async def get_run(self, session_id: str, run_id: UUID) -> Run | None:
        """Читает Run строго по паре (session_id, run_id)."""
        async with self._session_factory() as db:
            stmt = (
                select(Run)
                .join(Session, Session.id == Run.session_id)
                .where(Run.id == run_id, Run.session_id == session_id, Session.status != "deleted")
            )
            result = await db.execute(stmt)
            return result.scalar_one_or_none()

    async def create_session(
        self,
        session_id: str | None = None,
        *,
        title: str | None = None,
        description: str | None = None,
    ) -> Session:
        """Создаёт новую сессию со статусом 'active'."""
        actual_session_id = session_id if session_id is not None else str(uuid4())
        async with self._session_factory() as db:
            stmt = (
                pg_insert(Session)
                .values(
                    id=actual_session_id,
                    status="active",
                    title=title,
                    description=description,
                )
                .on_conflict_do_nothing(index_elements=[Session.id])
                .returning(Session)
            )
            created = (await db.execute(stmt)).scalar_one_or_none()
            if created is None:
                await db.rollback()
                raise SessionAlreadyExistsError(actual_session_id)
            await db.commit()
            return created

    async def update_session(
        self,
        session_id: str,
        *,
        title: str | None | object = _UNSET,
        description: str | None | object = _UNSET,
        pinned: bool | object = _UNSET,
    ) -> Session | None:
        """Обновляет метаданные и закрепление активного чата."""
        values: dict[str, object] = {"updated_at": func.clock_timestamp()}
        if title is not _UNSET:
            values["title"] = title
        if description is not _UNSET:
            values["description"] = description
        if pinned is not _UNSET:
            values["pinned"] = pinned

        async with self._session_factory() as db:
            try:
                await lock_session(db, session_id)
            except SessionUnavailableError:
                return None
            stmt = (
                update(Session).where(Session.id == session_id).values(**values).returning(Session)
            )
            updated = (await db.execute(stmt)).scalar_one_or_none()
            if updated is None:
                await db.rollback()
                return None
            await db.commit()
            return updated

    async def archive_session(self, session_id: str) -> Session:
        """Переводит активный чат в архив и снимает закрепление."""
        return await self._change_session_status(session_id, "archived")

    async def restore_session(self, session_id: str) -> Session:
        """Восстанавливает архивный чат без закрепления."""
        return await self._change_session_status(session_id, "active")

    async def delete_session(self, session_id: str) -> None:
        """Терминально скрывает чат, сохраняя все связанные записи."""
        await self._change_session_status(session_id, "deleted")

    async def _change_session_status(self, session_id: str, status: str) -> Session:
        async with self._session_factory() as db:
            session = await lock_session(db, session_id, allow_archived=True)
            if session.status == status:
                return session
            active_run = await db.scalar(
                select(Run.id)
                .where(Run.session_id == session_id, Run.status.in_(ACTIVE_RUN_STATUSES))
                .limit(1)
            )
            if active_run is not None:
                raise ActiveRunConflictError(session_id)
            session.status = status
            session.pinned = False
            await db.commit()
            return session

    async def list_sessions(
        self,
        *,
        status: str | None = "active",
        limit: int = 50,
        offset: int = 0,
    ) -> list[SessionSummary]:
        """Возвращает список сессий одним SQL-запросом в read-only транзакции без N+1."""
        active_priority = case((Run.status.in_(ACTIVE_RUN_STATUSES), 0), else_=1)
        latest_run_sq = (
            select(
                Run.session_id.label("session_id"),
                Run.status.label("run_status"),
                Run.updated_at.label("run_updated_at"),
            )
            .distinct(Run.session_id)
            .order_by(
                Run.session_id,
                active_priority.asc(),
                Run.updated_at.desc(),
                Run.created_at.desc(),
                Run.id.desc(),
            )
            .subquery("latest_run")
        )
        doc_stats_sq = (
            select(
                Document.session_id.label("session_id"),
                func.count(Document.id).label("documents_count"),
                func.max(Document.created_at).label("last_doc_at"),
            )
            .where(Document.deletion_pending.is_(False))
            .group_by(Document.session_id)
            .subquery("doc_stats")
        )
        message_stats_sq = (
            select(
                Message.session_id.label("session_id"),
                func.max(Message.created_at).label("last_message_at"),
            )
            .group_by(Message.session_id)
            .subquery("message_stats")
        )
        last_activity = func.greatest(
            Session.updated_at,
            func.coalesce(latest_run_sq.c.run_updated_at, Session.updated_at),
            func.coalesce(doc_stats_sq.c.last_doc_at, Session.updated_at),
            func.coalesce(message_stats_sq.c.last_message_at, Session.updated_at),
        )

        stmt = (
            select(
                Session.id,
                Session.status,
                Session.title,
                Session.description,
                Session.pinned,
                Session.created_at,
                last_activity.label("last_activity"),
                message_stats_sq.c.last_message_at,
                latest_run_sq.c.run_status,
                func.coalesce(doc_stats_sq.c.documents_count, 0).label("documents_count"),
            )
            .outerjoin(latest_run_sq, latest_run_sq.c.session_id == Session.id)
            .outerjoin(doc_stats_sq, doc_stats_sq.c.session_id == Session.id)
            .outerjoin(message_stats_sq, message_stats_sq.c.session_id == Session.id)
            .where(Session.status != "deleted")
        )
        if status is not None and status != "all":
            stmt = stmt.where(Session.status == status)
        stmt = (
            stmt.order_by(last_activity.desc(), Session.created_at.desc(), Session.id.desc())
            .limit(limit)
            .offset(offset)
        )

        async with self._session_factory() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            result = await db.execute(stmt)
            return [
                SessionSummary(
                    session_id=row.id,
                    status=row.status,
                    title=row.title,
                    description=row.description,
                    created_at=row.created_at,
                    updated_at=row.last_activity,
                    last_run_status=row.run_status,
                    documents_count=int(row.documents_count),
                    last_message_at=row.last_message_at,
                    pinned=row.pinned,
                )
                for row in result.all()
            ]

    async def get_session_snapshot(self, session_id: str) -> SessionSnapshot | None:
        """Читает полный агрегированный снимок сессии в одной короткой read-only транзакции."""
        active_priority = case((Run.status.in_(ACTIVE_RUN_STATUSES), 0), else_=1)
        role_order = case((Message.role == "user", 0), else_=1)

        async with self._session_factory() as db:
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

            session = await db.scalar(
                select(Session).where(Session.id == session_id, Session.status != "deleted")
            )
            if session is None:
                return None

            target_run = await db.scalar(
                select(Run)
                .where(Run.session_id == session_id)
                .order_by(
                    active_priority.asc(),
                    Run.updated_at.desc(),
                    Run.created_at.desc(),
                    Run.id.desc(),
                )
                .limit(1)
            )
            if target_run is not None and target_run.status in ACTIVE_RUN_STATUSES:
                active_run: Run | None = target_run
                last_run: Run | None = None
            else:
                active_run = None
                last_run = target_run

            messages_result = await db.execute(
                select(Message)
                .where(Message.session_id == session_id)
                .order_by(
                    Message.created_at.asc(),
                    Message.sequence.asc(),
                    role_order.asc(),
                    Message.id.asc(),
                )
            )
            messages = list(messages_result.scalars().all())

            documents_result = await db.execute(
                select(Document)
                .where(Document.session_id == session_id, Document.deletion_pending.is_(False))
                .order_by(Document.created_at.asc(), Document.id.asc())
            )
            documents = list(documents_result.scalars().all())

            activity_timestamps = [session.updated_at]
            if target_run is not None:
                activity_timestamps.append(target_run.updated_at)
            if documents:
                activity_timestamps.append(max(doc.created_at for doc in documents))
            if messages:
                activity_timestamps.append(max(msg.created_at for msg in messages))

            return SessionSnapshot(
                session=session,
                updated_at=max(activity_timestamps),
                active_run=active_run,
                last_run=last_run,
                messages=messages,
                documents=documents,
            )
