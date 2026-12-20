"""Public API projections and local workspace state."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_INPUT = "waiting_for_input"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE_STATUSES = {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING_FOR_INPUT}


class Document(BaseModel):
    id: str
    session_id: str
    filename: str
    content_type: str
    size_bytes: int
    doc_type: str | None = None
    derived_from: str | None = None
    created_at: datetime
    run_id: str | None = None
    kind: str = "input"  # input, check_protocol, corrected_document


class Question(BaseModel):
    """Вопрос графа: ответ — текст кнопки или свой текст пользователя."""

    question_id: str
    type: str
    question: str
    options: list[str] = []
    change_id: str | None = None
    edits: list[str] | None = None


class Run(BaseModel):
    run_id: str
    session_id: str
    status: RunStatus
    created_at: datetime | None = None
    updated_at: datetime | None = None
    question: Question | None = None
    reply: str | None = None
    files: list[Document] = []
    error_message: str | None = None
    cancel_requested_at: datetime | None = None


class Message(BaseModel):
    id: str
    run_id: str | None = None
    role: Literal["user", "assistant"]
    content: str
    sequence: int
    created_at: datetime
    attachments: list["MessageAttachment"] = []


class AttachmentItem(BaseModel):
    upload_id: str
    filename: str
    status: Literal["unknown", "rejected", "skipped", "uploaded"] = "unknown"
    detail: str | None = None
    document_id: str | None = None


class MessageAttachment(BaseModel):
    attachment_id: str
    filename: str
    kind: Literal["file", "zip"]
    items: list[AttachmentItem] = []


class SessionMetadata(BaseModel):
    session_id: str
    title: str | None = None
    description: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    status: Literal["active", "archived", "deleted"] = "active"
    pinned: bool = False


class SessionList(BaseModel):
    items: list[SessionMetadata]


class Snapshot(SessionMetadata):
    """Состояние сессии на сервере: диалог, документы, активный или последний запуск."""

    active_run: Run | None = None
    last_run: Run | None = None
    messages: list[Message] = []
    documents: list[Document] = []


@dataclass
class UploadOutcome:
    filename: str
    status: Literal["confirmed", "unconfirmed", "not_sent"]
    detail: str = ""


@dataclass
class UploadReport:
    items: list[UploadOutcome] = field(default_factory=list)
    notices: list[tuple[str, str]] = field(default_factory=list)

    @property
    def summary(self) -> str:
        confirmed = sum(item.status == "confirmed" for item in self.items)
        unconfirmed = sum(item.status == "unconfirmed" for item in self.items)
        return f"Загружено: {confirmed}; не подтверждено: {unconfirmed}"


@dataclass
class DeleteOutcome:
    doc_id: str
    filename: str
    confirmed: bool
    detail: str = ""


@dataclass
class DeleteReport:
    items: list[DeleteOutcome] = field(default_factory=list)

    @property
    def summary(self) -> str:
        confirmed = sum(item.confirmed for item in self.items)
        return f"Удалено: {confirmed}; не подтверждено: {len(self.items) - confirmed}"


@dataclass
class Project:
    """Server session and the transient state of its widgets."""

    session_id: str
    name: str
    description: str = ""
    documents: list[Document] = field(default_factory=list)
    documents_loaded: bool = False
    run_id: str | None = None
    run: Run | None = None
    pending_deletes: dict[str, str] = field(default_factory=dict)
    downloads: dict[str, bytes] = field(default_factory=dict)
    notices: list[tuple[str, str]] = field(default_factory=list)
    upload_epoch: int = 0
    last_upload: UploadReport | None = None
    selection_mode: bool = False
    selected_documents: set[str] = field(default_factory=set)
    selection_revision: int = 0
    last_deletion: DeleteReport | None = None
    messages: list[Message] = field(default_factory=list)  # диалог с сервера
    outputs: list[Document] = field(default_factory=list)  # протоколы и исправленные документы
    created_at: datetime | None = None
    updated_at: datetime | None = None
    archived: bool = False
    pinned: bool = False
    pending_messages: dict[str, dict] = field(default_factory=dict)
    pending_runs: set[str] = field(default_factory=set)
    last_submitted_message_id: str | None = None
    last_submission_outcome: bool | None = None
    draft_text: str = ""
    draft_files: list[tuple[str, bytes, str]] = field(default_factory=list)
    draft_picker_epoch: int = 0
    draft_message_id: str | None = None
    draft_message_saved: bool = False
    draft_upload_ids: dict[str, str] = field(default_factory=dict)
    pending_uploads: dict[str, tuple[str, bytes, str]] = field(default_factory=dict)

    def clear_draft(self) -> None:
        self.draft_text = ""
        self.draft_files = []
        self.draft_message_id = None
        self.draft_message_saved = False
        self.draft_upload_ids.clear()
        self.upload_epoch += 1
        self.draft_picker_epoch += 1

    @classmethod
    def from_session(cls, session: SessionMetadata) -> "Project":
        project = cls(session.session_id, "")
        project.apply_metadata(session)
        return project

    def apply_metadata(self, session: SessionMetadata) -> None:
        self.name = session.title or f"Проект {self.session_id[:8]}"
        self.description = session.description or ""
        self.archived = session.status == "archived"
        self.pinned = session.pinned
        if session.created_at is not None:
            self.created_at = session.created_at
        if session.updated_at is not None:
            self.record_activity(session.updated_at)

    def record_activity(self, moment: datetime) -> None:
        current = self.updated_at
        if current is None or moment.replace(tzinfo=moment.tzinfo or UTC) > current.replace(
            tzinfo=current.tzinfo or UTC
        ):
            self.updated_at = moment

    @property
    def sidebar_order(self) -> tuple[datetime, datetime, str]:
        """Match server recency, then its stable created_at/id tiebreakers."""
        moment = self.updated_at or self.created_at or datetime.min
        created = self.created_at or datetime.min
        return (
            moment.replace(tzinfo=moment.tzinfo or UTC),
            created.replace(tzinfo=created.tzinfo or UTC),
            self.session_id,
        )

    @property
    def active(self) -> bool:
        return self.run is not None and self.run.status in ACTIVE_STATUSES


def reconcile_projects(
    projects: dict[str, Project],
    sessions: list[SessionMetadata],
    *,
    confirmed_missing: set[str] | frozenset[str] = frozenset(),
) -> tuple[set[str], bool]:
    """Merge sidebar metadata and evict omissions only after an ID lookup confirms absence."""
    available = {session.session_id: session for session in sessions if session.status != "deleted"}
    omitted = projects.keys() - available.keys()
    removed = omitted & confirmed_missing
    changed = bool(removed)
    for session_id, session in available.items():
        project = projects.get(session_id)
        if project is None:
            projects[session_id] = Project.from_session(session)
            changed = True
            continue
        previous = (
            project.name,
            project.description,
            project.archived,
            project.pinned,
            project.created_at,
            project.updated_at,
        )
        project.apply_metadata(session)
        current = (
            project.name,
            project.description,
            project.archived,
            project.pinned,
            project.created_at,
            project.updated_at,
        )
        changed |= previous != current
    for session_id in removed:
        del projects[session_id]
    return set(removed), changed


class DiffRow(BaseModel):
    left_number: int | None
    left: str | None
    right_number: int | None
    right: str | None
