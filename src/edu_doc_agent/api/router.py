"""
Роутер для управления сессиями и запуска обработки.
"""

import asyncio
import logging
from collections.abc import Coroutine
from contextlib import suppress
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from arq.connections import ArqRedis
from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, status
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError

from edu_doc_agent.api.dependencies import (
    get_arq_pool,
    get_document_dao,
    get_message_dao,
    get_pubsub_redis,
    get_session_run_dao,
)
from edu_doc_agent.api.schemas import (
    AttachmentUpdateRequest,
    CreateSessionRequest,
    DocumentResponse,
    MessageResponse,
    MessageSubmissionRequest,
    PendingQuestionResponse,
    ProcessRequest,
    ProcessResponse,
    ReplyRequest,
    RunStatusResponse,
    SessionListResponse,
    SessionResponse,
    SessionSnapshotResponse,
    SessionSummaryResponse,
    UpdateSessionRequest,
)
from edu_doc_agent.api.sse import RunStreamResponse, open_run_stream, stream_run_events
from edu_doc_agent.api.validation import validate_session_id
from edu_doc_agent.dao import (
    ActiveRunConflictError,
    Document,
    DocumentDAO,
    InvalidRunStateError,
    Message,
    MessageDAO,
    PendingQuestionMismatchError,
    Run,
    Session,
    SessionAlreadyExistsError,
    SessionRunDAO,
)
from edu_doc_agent.dao.chat_state import (
    SessionReadOnlyError,
    SessionUnavailableError,
    SubmissionConflictError,
    SubmissionNotFoundError,
)
from edu_doc_agent.job_ids import process_session_job_id
from edu_doc_agent.worker.events import publish_committed_runs, publish_terminal_event

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/sessions", tags=["sessions"])

ENQUEUE_DEADLINE_SECONDS = 2.0


def _session_response(session: Session) -> SessionResponse:
    return SessionResponse(
        session_id=session.id,
        status=session.status,
        title=session.title,
        description=session.description,
        created_at=session.created_at,
        updated_at=session.updated_at,
        pinned=bool(getattr(session, "pinned", False)),
    )


def _message_response(message: Message) -> MessageResponse:
    payload = message.model_dump() if hasattr(message, "model_dump") else vars(message)
    return MessageResponse.model_validate(payload)


@router.post("/{session_id}/messages", status_code=201, response_model=MessageResponse)
async def create_message(
    session_id: Annotated[str, Path(...)],
    body: MessageSubmissionRequest,
    dao: Annotated[MessageDAO, Depends(get_message_dao)],
) -> MessageResponse:
    validate_session_id(session_id)
    try:
        message = await dao.create_submission(
            session_id=session_id,
            message_id=body.message_id,
            content=body.content,
            attachments=[item.model_dump(mode="json") for item in body.attachments],
        )
    except SessionUnavailableError as exc:
        raise HTTPException(404, "Сессия не найдена.") from exc
    except SessionReadOnlyError as exc:
        raise HTTPException(409, "Архивная сессия доступна только для чтения.") from exc
    except SubmissionConflictError as exc:
        raise HTTPException(409, "Конфликт идентификатора отправки.") from exc
    except SubmissionNotFoundError as exc:
        raise HTTPException(404, "Сообщение не найдено.") from exc
    return _message_response(message)


@router.patch(
    "/{session_id}/messages/{message_id}/attachments",
    status_code=200,
    response_model=MessageResponse,
)
async def update_message_attachments(
    session_id: Annotated[str, Path(...)],
    message_id: Annotated[UUID, Path(...)],
    body: AttachmentUpdateRequest,
    dao: Annotated[MessageDAO, Depends(get_message_dao)],
) -> MessageResponse:
    validate_session_id(session_id)
    try:
        message = await dao.add_attachments(
            session_id=session_id,
            message_id=message_id,
            attachments=[item.model_dump(mode="json") for item in body.attachments],
        )
    except (SessionUnavailableError, SubmissionNotFoundError) as exc:
        raise HTTPException(404, "Сообщение или сессия не найдены.") from exc
    except SessionReadOnlyError as exc:
        raise HTTPException(409, "Архивная сессия доступна только для чтения.") from exc
    except SubmissionConflictError as exc:
        raise HTTPException(409, "Конфликт идентификатора вложения.") from exc
    return _message_response(message)


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    """Забирает исключение брошенной задачи, чтобы не было 'exception never retrieved'."""
    with suppress(asyncio.CancelledError, Exception):
        task.exception()


def _build_run_status_response(
    run: Run,
    *,
    reply: str | None,
    output_docs: list[Document],
) -> RunStatusResponse:
    """Собирает RunStatusResponse по единому контракту для /runs/{run_id} и снимка сессии."""
    question: PendingQuestionResponse | None = None
    if run.status == "waiting_for_input":
        question_payload = run.pending_question_with_id
        if question_payload is not None:
            question = PendingQuestionResponse.model_validate(question_payload)

    files = [DocumentResponse.model_validate(doc) for doc in output_docs]
    error_message = run.error_message if run.status == "failed" else None

    return RunStatusResponse(
        run_id=run.id,
        session_id=run.session_id,
        status=run.status,
        cancel_requested_at=run.cancel_requested_at,
        question=question,
        reply=reply if run.status == "completed" else None,
        files=files,
        error_message=error_message,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


def _extract_run_reply(messages: list[Message], run: Run) -> str | None:
    """Извлекает финальный ответ assistant для completed-запуска из уже загруженной истории."""
    if run.status != "completed":
        return None
    for message in messages:
        if (
            message.run_id == run.id
            and message.role == "assistant"
            and message.sequence == run.resume_seq
        ):
            return message.content
    return None


async def run_with_deadline[T](coro: Coroutine[Any, Any, T], timeout: float) -> T:
    """
    Ждёт результат не дольше timeout секунд.

    В отличие от asyncio.timeout, не дожидается завершения отменённой задачи:
    очистка соединения (например, Pipeline.reset() с UNWATCH) может зависнуть
    вместе с Redis и продлить HTTP-запрос сверх дедлайна. Отменённая задача
    дочищается в фоне.
    """
    task = asyncio.create_task(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        # Клиент отключился: тоже не ждём очистку.
        task.cancel()
        task.add_done_callback(_consume_task_result)
        raise
    if task in done:
        return task.result()
    task.cancel()
    task.add_done_callback(_consume_task_result)
    raise TimeoutError


async def _compensate_failed_enqueue(
    dao: SessionRunDAO,
    session_id: str,
    run_id: UUID,
    redis: Redis,
) -> None:
    """Переводит Run в 'failed' после неподтверждённой постановки в Redis, если он ещё 'queued'."""
    try:
        if await dao.mark_failed_if_queued(
            run_id,
            error_message="Не удалось поставить задачу в очередь. Повторите попытку позже.",
        ):
            await publish_committed_runs(redis, dao, [run_id], step=(0, 0))
    except Exception:
        logger.exception(
            "Failed to compensate queued run after enqueue error. session_id=%s, run_id=%s",
            session_id,
            run_id,
        )


async def _compensate_failed_resume(
    dao: SessionRunDAO,
    session_id: str,
    run_id: UUID,
    *,
    expected_resume_seq: int,
    expected_reconcile_attempts: int,
    pending_question: dict[str, Any],
    redis: Redis,
) -> None:
    """Возвращает Run в 'waiting_for_input' после сбоя постановки resume-job в Redis."""
    try:
        if await dao.compensate_failed_resume(
            run_id,
            expected_resume_seq=expected_resume_seq,
            expected_reconcile_attempts=expected_reconcile_attempts,
            pending_question=pending_question,
        ):
            await publish_committed_runs(
                redis, dao, [run_id], step=(expected_resume_seq, expected_reconcile_attempts)
            )
    except Exception:
        logger.exception(
            "Failed to compensate resumed run after enqueue error. session_id=%s, run_id=%s",
            session_id,
            run_id,
        )


@router.post(
    "/{session_id}/process",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ProcessResponse,
)
async def process_session(
    session_id: Annotated[str, Path(..., description="ID сессии пользователя")],
    body: ProcessRequest,
    redis_pool: Annotated[ArqRedis, Depends(get_arq_pool)],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
) -> ProcessResponse:
    """
    Запускает асинхронную проверку и обработку образовательной программы.
    Фиксирует Session, Run ('queued') и исходное сообщение пользователя в PostgreSQL
    до постановки в очередь Redis.
    """
    validate_session_id(session_id)
    run_id = uuid4()

    try:
        if body.message_id is not None:
            run, created = await dao.create_queued_run_for_message(
                session_id, body.message_id, action=body.action
            )
            run_id = run.id
            if not created:
                return ProcessResponse(run_id=run_id, session_id=session_id, status=run.status)
        else:
            await dao.create_queued_run(
                session_id=session_id,
                run_id=run_id,
                input_message=body.message,
                action=body.action,
            )
        run_id_str = str(run_id)
    except ActiveRunConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Для данной сессии уже выполняется активный запуск.",
        ) from e
    except SessionUnavailableError as e:
        raise HTTPException(status_code=404, detail="Сессия не найдена.") from e
    except SessionReadOnlyError as e:
        raise HTTPException(
            status_code=409, detail="Архивная сессия доступна только для чтения."
        ) from e
    except SubmissionNotFoundError as e:
        raise HTTPException(status_code=404, detail="Сообщение не найдено.") from e
    except SubmissionConflictError as e:
        raise HTTPException(status_code=409, detail="Отправка не готова к обработке.") from e

    # Отправляем задачу в очередь Redis
    try:
        job = await run_with_deadline(
            redis_pool.enqueue_job(
                "process_session_task",
                session_id=session_id,
                run_id=run_id_str,
                _job_id=run_id_str,
            ),
            ENQUEUE_DEADLINE_SECONDS,
        )

    except asyncio.CancelledError:
        await asyncio.shield(_compensate_failed_enqueue(dao, session_id, run_id, redis_pool))
        raise

    except TimeoutError as e:
        await _compensate_failed_enqueue(dao, session_id, run_id, redis_pool)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Очередь задач временно недоступна. Повторите попытку позже.",
        ) from e

    except RedisError as e:
        logger.error("Redis connection error for session %s: %s", session_id, e)
        await _compensate_failed_enqueue(dao, session_id, run_id, redis_pool)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Сервис очередей недоступен. Повторите попытку позже.",
        ) from e

    except Exception as e:
        logger.error("Failed to enqueue job for session %s: %s", session_id, e)
        await _compensate_failed_enqueue(dao, session_id, run_id, redis_pool)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Внутренняя ошибка при постановке задачи в очередь.",
        ) from e

    if job is None:
        # ARQ возвращает None и при WatchError после обрыва соединения.
        # Подтверждения нет; переводим только ещё не взятый воркером run ('queued') в 'failed'.
        await _compensate_failed_enqueue(dao, session_id, run_id, redis_pool)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Постановка задания не подтверждена. Результат записи неизвестен.",
        )

    # Возвращаем ответ клиенту, не дожидаясь завершения задачи
    return ProcessResponse(run_id=run_id, session_id=session_id, status="queued")


@router.get(
    "/{session_id}/runs/{run_id}",
    status_code=status.HTTP_200_OK,
    response_model=RunStatusResponse,
)
async def get_run_status(
    session_id: Annotated[str, Path(..., description="ID сессии пользователя")],
    run_id: Annotated[UUID, Path(..., description="ID запуска (run_id)")],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
    message_dao: Annotated[MessageDAO, Depends(get_message_dao)],
    document_dao: Annotated[DocumentDAO, Depends(get_document_dao)],
) -> RunStatusResponse:
    """
    Возвращает канонический статус запуска, вопрос/ответ и выходные документы из PostgreSQL.
    Не обращается к Redis.
    """
    validate_session_id(session_id)

    run = await dao.get_run(session_id=session_id, run_id=run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Запуск не найден в рамках указанной сессии.",
        )

    reply: str | None = None
    if run.status == "completed":
        reply = await message_dao.get_message_content(
            session_id=session_id,
            run_id=run_id,
            role="assistant",
            sequence=run.resume_seq,
        )

    output_docs = await document_dao.list_by_run(session_id=session_id, run_id=run_id)
    return _build_run_status_response(run, reply=reply, output_docs=output_docs)


@router.get(
    "/{session_id}/runs/{run_id}/events",
    status_code=status.HTTP_200_OK,
    response_class=StreamingResponse,
)
async def stream_run_progress(
    request: Request,
    session_id: Annotated[str, Path(..., description="ID сессии пользователя")],
    run_id: Annotated[UUID, Path(..., description="ID запуска (run_id)")],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
    message_dao: Annotated[MessageDAO, Depends(get_message_dao)],
    pubsub_redis: Annotated[Redis | None, Depends(get_pubsub_redis)],
) -> StreamingResponse:
    """
    SSE-поток прогресса выполнения и генерации итогового ответа запуска.
    Сначала подписывается на Redis-канал и читает буфер, затем проверяет статус в PostgreSQL.
    """
    validate_session_id(session_id)

    stream = await open_run_stream(pubsub_redis, run_id)
    try:
        run = await dao.get_run(session_id=session_id, run_id=run_id)
    except BaseException:
        await stream.aclose()
        raise

    if run is None:
        await stream.aclose()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Запуск не найден в рамках указанной сессии.",
        )

    return RunStreamResponse(stream, stream_run_events(request, run, stream, dao, message_dao))


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=SessionResponse,
)
async def create_session(
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
    body: Annotated[CreateSessionRequest | None, Body()] = None,
) -> SessionResponse:
    """Создаёт новую сессию (с серверным или опциональным session_id) в статусе active."""
    requested_id = body.session_id if body is not None else None
    title = body.title if body is not None else None
    description = body.description if body is not None else None
    try:
        session = await dao.create_session(
            session_id=requested_id,
            title=title,
            description=description,
        )
    except SessionAlreadyExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Сессия с указанным идентификатором уже существует.",
        ) from exc

    return _session_response(session)


@router.post(
    "/{session_id}/runs/{run_id}/reply",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=RunStatusResponse,
)
async def reply_to_run(
    session_id: Annotated[str, Path(..., description="ID сессии пользователя")],
    run_id: Annotated[UUID, Path(..., description="ID запуска (run_id)")],
    body: ReplyRequest,
    redis_pool: Annotated[ArqRedis, Depends(get_arq_pool)],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
    document_dao: Annotated[DocumentDAO, Depends(get_document_dao)],
) -> RunStatusResponse:
    """Передаёт ответ пользователя и возобновляет приостановленный запуск."""
    validate_session_id(session_id)

    try:
        resumed = await dao.resume_waiting_run(
            session_id=session_id,
            run_id=run_id,
            question_id=body.question_id,
            answer=body.answer,
        )
    except PendingQuestionMismatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ответ относится к другому вопросу. Получите актуальный статус запуска.",
        ) from exc
    except InvalidRunStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Запуск не ожидает ответа пользователя.",
        ) from exc
    except SessionReadOnlyError as exc:
        raise HTTPException(409, "Архивная сессия доступна только для чтения.") from exc

    if resumed is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Запуск не найден в рамках указанной сессии.",
        )

    run = resumed.run
    run_id_str = str(run_id)
    job_id = process_session_job_id(
        run_id_str, resume_seq=run.resume_seq, reconcile_attempts=run.reconcile_attempts
    )

    async def _compensate() -> None:
        await _compensate_failed_resume(
            dao,
            session_id,
            run_id,
            expected_resume_seq=run.resume_seq,
            expected_reconcile_attempts=run.reconcile_attempts,
            pending_question=resumed.previous_pending_question,
            redis=redis_pool,
        )

    try:
        job = await run_with_deadline(
            redis_pool.enqueue_job(
                "process_session_task",
                session_id=session_id,
                run_id=run_id_str,
                expected_reconcile_attempts=run.reconcile_attempts,
                is_resume=True,
                resume_seq=run.resume_seq,
                _job_id=job_id,
            ),
            ENQUEUE_DEADLINE_SECONDS,
        )
    except asyncio.CancelledError:
        await asyncio.shield(_compensate())
        raise
    except TimeoutError as exc:
        await _compensate()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Очередь задач временно недоступна. Повторите отправку ответа позже.",
        ) from exc
    except RedisError as exc:
        logger.error("Redis connection error on reply for session %s: %s", session_id, exc)
        await _compensate()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Сервис очередей недоступен. Повторите отправку ответа позже.",
        ) from exc
    except Exception as exc:
        logger.error("Failed to enqueue resume job for session %s: %s", session_id, exc)
        await _compensate()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Внутренняя ошибка при постановке задачи возобновления в очередь.",
        ) from exc

    if job is None:
        await _compensate()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Постановка задания возобновления не подтверждена. Повторите попытку.",
        )

    output_docs = await document_dao.list_by_run(session_id=session_id, run_id=run_id)
    return _build_run_status_response(run, reply=None, output_docs=output_docs)


@router.post(
    "/{session_id}/runs/{run_id}/cancel",
    status_code=status.HTTP_200_OK,
    response_model=RunStatusResponse,
)
async def cancel_run(
    session_id: Annotated[str, Path(..., description="ID сессии пользователя")],
    run_id: Annotated[UUID, Path(..., description="ID запуска (run_id)")],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
    message_dao: Annotated[MessageDAO, Depends(get_message_dao)],
    document_dao: Annotated[DocumentDAO, Depends(get_document_dao)],
    pubsub_redis: Annotated[Redis | None, Depends(get_pubsub_redis)],
) -> RunStatusResponse:
    """Запрашивает отмену running или сразу отменяет queued / waiting_for_input."""
    validate_session_id(session_id)

    try:
        run = await dao.cancel_run(session_id=session_id, run_id=run_id)
    except SessionReadOnlyError as exc:
        raise HTTPException(409, "Архивная сессия доступна только для чтения.") from exc

    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Запуск не найден в рамках указанной сессии.",
        )

    if run.status == "cancelled":
        await publish_terminal_event(pubsub_redis, run)

    output_docs = await document_dao.list_by_run(session_id=session_id, run_id=run_id)
    reply = None
    if run.status == "completed":
        reply = await message_dao.get_message_content(
            session_id=session_id, run_id=run_id, role="assistant", sequence=run.resume_seq
        )
    return _build_run_status_response(run, reply=reply, output_docs=output_docs)


@router.patch(
    "/{session_id}",
    status_code=status.HTTP_200_OK,
    response_model=SessionResponse,
)
async def update_session(
    session_id: Annotated[str, Path(..., description="ID сессии пользователя")],
    body: UpdateSessionRequest,
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
) -> SessionResponse:
    """Обновляет название и/или описание существующей сессии."""
    validate_session_id(session_id)
    fields = body.model_fields_set
    kwargs: dict[str, object] = {}
    if "title" in fields:
        kwargs["title"] = body.title
    if "description" in fields:
        kwargs["description"] = body.description
    if "pinned" in fields:
        kwargs["pinned"] = body.pinned

    try:
        session = await dao.update_session(session_id, **kwargs)
    except SessionReadOnlyError as exc:
        raise HTTPException(409, "Архивная сессия доступна только для чтения.") from exc
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Сессия не найдена.",
        )

    return _session_response(session)


@router.post("/{session_id}/archive", response_model=SessionResponse)
async def archive_session(
    session_id: Annotated[str, Path(...)],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
) -> SessionResponse:
    validate_session_id(session_id)
    try:
        session = await dao.archive_session(session_id)
    except ActiveRunConflictError as exc:
        raise HTTPException(409, "Нельзя архивировать сессию с активным запуском.") from exc
    except SessionUnavailableError as exc:
        raise HTTPException(404, "Сессия не найдена.") from exc
    return _session_response(session)


@router.post("/{session_id}/restore", response_model=SessionResponse)
async def restore_session(
    session_id: Annotated[str, Path(...)],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
) -> SessionResponse:
    """Возвращает архивный чат в список активных."""
    validate_session_id(session_id)
    try:
        session = await dao.restore_session(session_id)
    except ActiveRunConflictError as exc:
        raise HTTPException(409, "Нельзя восстановить сессию с активным запуском.") from exc
    except SessionUnavailableError as exc:
        raise HTTPException(404, "Сессия не найдена.") from exc
    return _session_response(session)


@router.delete("/{session_id}", status_code=204)
async def delete_session(
    session_id: Annotated[str, Path(...)],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
) -> None:
    validate_session_id(session_id)
    try:
        await dao.delete_session(session_id)
    except ActiveRunConflictError as exc:
        raise HTTPException(409, "Нельзя удалить сессию с активным запуском.") from exc
    except SessionUnavailableError as exc:
        raise HTTPException(404, "Сессия не найдена.") from exc


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=SessionListResponse,
)
async def list_sessions(
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
    session_status: Annotated[
        Literal["active", "archived", "all"],
        Query(alias="status", description="Фильтр по статусу (по умолчанию active)"),
    ] = "active",
    limit: Annotated[int, Query(ge=1, le=200, description="Максимум записей")] = 50,
    offset: Annotated[int, Query(ge=0, description="Смещение для пагинации")] = 0,
) -> SessionListResponse:
    """Возвращает список сессий, отсортированных по дате последней активности (DESC)."""
    status_filter = None if session_status == "all" else session_status
    summaries = await dao.list_sessions(status=status_filter, limit=limit, offset=offset)
    return SessionListResponse(
        items=[
            SessionSummaryResponse(
                session_id=item.session_id,
                status=item.status,
                title=item.title,
                description=item.description,
                created_at=item.created_at,
                updated_at=item.updated_at,
                last_run_status=item.last_run_status,
                documents_count=item.documents_count,
                last_message_at=item.last_message_at,
                pinned=bool(getattr(item, "pinned", False)),
            )
            for item in summaries
        ]
    )


@router.get(
    "/{session_id}",
    status_code=status.HTTP_200_OK,
    response_model=SessionSnapshotResponse,
)
async def get_session_snapshot(
    session_id: Annotated[str, Path(..., description="ID сессии пользователя")],
    dao: Annotated[SessionRunDAO, Depends(get_session_run_dao)],
) -> SessionSnapshotResponse:
    """Возвращает полный агрегированный снимок сессии за один HTTP-запрос."""
    validate_session_id(session_id)
    snapshot = await dao.get_session_snapshot(session_id)
    if snapshot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Сессия не найдена.",
        )

    def _to_run_response(run: Run | None) -> RunStatusResponse | None:
        if run is None:
            return None
        output_docs = [
            doc for doc in snapshot.documents if doc.run_id == run.id and doc.kind != "input"
        ]
        reply = _extract_run_reply(snapshot.messages, run)
        return _build_run_status_response(run, reply=reply, output_docs=output_docs)

    return SessionSnapshotResponse(
        session_id=snapshot.session.id,
        status=snapshot.session.status,
        pinned=bool(getattr(snapshot.session, "pinned", False)),
        title=snapshot.session.title,
        description=snapshot.session.description,
        created_at=snapshot.session.created_at,
        updated_at=snapshot.updated_at,
        active_run=_to_run_response(snapshot.active_run),
        last_run=_to_run_response(snapshot.last_run),
        messages=[MessageResponse.model_validate(msg) for msg in snapshot.messages],
        documents=[DocumentResponse.model_validate(doc) for doc in snapshot.documents],
    )
