"""Адаптер между SessionRunner (ARQ) и графом LangGraph (orchestration.session)."""

import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from langgraph.graph.state import CompiledStateGraph

from edu_doc_agent.async_work import drain_thread_operations
from edu_doc_agent.dao import DocumentDAO, FileStorage, MessageDAO, SessionRunDAO
from edu_doc_agent.dao.documents import OutputDocumentKind
from edu_doc_agent.orchestration.output import write_guard
from edu_doc_agent.orchestration.session import Turn, run_turn
from edu_doc_agent.orchestration.state import Action, InputFile, OutputFile
from edu_doc_agent.worker.events import RunEventPublisher
from edu_doc_agent.worker.outcomes import (
    OutputFileSpec,
    PendingQuestion,
    RunOutcome,
    completed,
    waiting_for_input,
)

logger = logging.getLogger(__name__)

_OUTPUT_CONTENT_TYPES: dict[str, str] = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pdf": "application/pdf",
    ".md": "text/markdown",
    ".json": "application/json",
}
_DEFAULT_CONTENT_TYPE = "application/octet-stream"
_CANCEL_CHECK_INTERVAL_SECONDS = 0.25


def _guess_content_type(filename: str) -> str:
    return _OUTPUT_CONTENT_TYPES.get(Path(filename).suffix.lower(), _DEFAULT_CONTENT_TYPE)


def _parse_uuid(value: str | None) -> UUID | None:
    if not value:
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


class GraphSessionAdapter:
    """Адаптирует запуск шага графа (run_turn) под контракт SessionRunner."""

    def __init__(
        self,
        *,
        graph: CompiledStateGraph,
        dao: SessionRunDAO,
        document_dao: DocumentDAO,
        message_dao: MessageDAO,
        storage: FileStorage,
        redis: Any | None = None,
    ) -> None:
        self._graph = graph
        self._dao = dao
        self._document_dao = document_dao
        self._message_dao = message_dao
        self._storage = storage
        self._redis = redis

    async def __call__(
        self,
        session_id: str,
        *,
        run_id: UUID,
        is_resume: bool = False,
        resume_seq: int = 0,
        generation: int = 0,
    ) -> RunOutcome:
        run = await self._dao.get_run(session_id=session_id, run_id=run_id)
        if run is None:
            raise RuntimeError(f"Run {run_id} not found for session {session_id!r}")

        if is_resume or resume_seq > 0:
            message = await self._message_dao.get_message_content(
                session_id=session_id,
                run_id=run_id,
                role="user",
                sequence=resume_seq,
            )
            if message is None:
                raise RuntimeError(
                    f"Resume message not found: run_id={run_id}, resume_seq={resume_seq}"
                )
            input_files: list[InputFile] | None = None
            action: Action | None = None
        else:
            message = run.input_message
            action = cast(Action | None, run.action)
            documents = await self._document_dao.list_by_session(session_id)
            input_files = [
                {
                    "document_id": str(doc.id),
                    "storage_key": doc.storage_key,
                    "filename": doc.filename,
                }
                for doc in documents
                if doc.kind == "input"
            ]

        logger.info(
            "Запуск шага графа: session_id=%s, run_id=%s, resume_seq=%d, input_files=%d",
            session_id,
            run_id,
            resume_seq,
            len(input_files) if input_files is not None else 0,
        )

        cancel_checked_at = 0.0
        cancel_detected = False

        async def is_cancelled() -> bool:
            nonlocal cancel_checked_at, cancel_detected
            if cancel_detected:
                return True
            now = asyncio.get_running_loop().time()
            if now - cancel_checked_at < _CANCEL_CHECK_INTERVAL_SECONDS:
                return False
            cancel_checked_at = now
            if await self._dao.cancellation_pending(run_id, resume_seq, generation):
                cancel_detected = True
                return True
            return False

        async def check_cancel() -> None:
            if await is_cancelled():
                raise asyncio.CancelledError

        thread_id = await self._dao.prepare_graph_step(run_id, resume_seq, generation)
        if thread_id is None:
            raise asyncio.CancelledError
        publisher = (
            RunEventPublisher(
                redis=self._redis,
                is_cancelled=is_cancelled,
                run_id=run_id,
                resume_seq=resume_seq,
                generation=generation,
            )
            if self._redis is not None
            else None
        )
        token = write_guard.set(lambda: self._dao.guard_graph_write(run_id, resume_seq, generation))
        try:
            async with drain_thread_operations():
                turn: Turn = await run_turn(
                    self._graph,
                    thread_id,
                    str(run_id),
                    message,
                    files=input_files,
                    files_are_snapshot=input_files is not None,
                    action=action,
                    resume_seq=resume_seq,
                    check_cancel=check_cancel,
                    on_event=publisher.emit if publisher is not None else None,
                )
                file_specs = await self._build_output_specs(session_id, turn.files)
        finally:
            if publisher is not None:
                await publisher.aclose()
            write_guard.reset(token)

        logger.info(
            "Шаг графа завершён: session_id=%s, run_id=%s, has_question=%s, output_files=%d",
            session_id,
            run_id,
            turn.question is not None,
            len(file_specs),
        )

        if turn.question is not None:
            q = turn.question
            pending = PendingQuestion(
                type=q["type"],
                question=q["question"].replace("\x00", ""),
                options=tuple(q.get("options") or ()),
                change_id=q.get("change_id"),
            )
            return replace(waiting_for_input(pending, file_specs), graph_thread_id=thread_id)

        return replace(completed(turn.reply, file_specs), graph_thread_id=thread_id)

    async def _build_output_specs(
        self,
        session_id: str,
        files: list[OutputFile],
    ) -> list[OutputFileSpec]:
        specs: list[OutputFileSpec] = []
        for item in files:
            content = await self._storage.read(item["storage_key"])
            derived_from = _parse_uuid(item.get("derived_from_id"))
            if derived_from is not None:
                source_doc = await self._document_dao.get_document(session_id, derived_from)
                if source_doc is None:
                    derived_from = None
            specs.append(
                OutputFileSpec(
                    filename=item["filename"],
                    content_type=_guess_content_type(item["filename"]),
                    size_bytes=len(content),
                    storage_key=item["storage_key"],
                    kind=cast(OutputDocumentKind, item["kind"]),
                    derived_from=derived_from,
                )
            )
        return specs
