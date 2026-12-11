"""Public API projections and local workspace state."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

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


class Message(BaseModel):
    id: str
    run_id: str
    role: Literal["user", "assistant"]
    content: str
    sequence: int
    created_at: datetime


class SessionMetadata(BaseModel):
    session_id: str
    title: str | None = None
    description: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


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
class UserSubmission:
    """Local presentation of an input; never a server conversation record."""

    text: str
    filenames: tuple[str, ...] = ()
    notices: tuple[tuple[str, str], ...] = ()
    upload_report: UploadReport | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: str = field(default_factory=lambda: uuid4().hex)
    run_id: str | None = None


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
    submissions: list[UserSubmission] = field(default_factory=list)
    last_upload: UploadReport | None = None
    selection_mode: bool = False
    selected_documents: set[str] = field(default_factory=set)
    selection_revision: int = 0
    last_deletion: DeleteReport | None = None
    messages: list[Message] = field(default_factory=list)  # диалог с сервера
    outputs: list[Document] = field(default_factory=list)  # протоколы и исправленные документы
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_session(cls, session: SessionMetadata) -> "Project":
        project = cls(session.session_id, "")
        project.apply_metadata(session)
        return project

    def apply_metadata(self, session: SessionMetadata) -> None:
        self.name = session.title or f"Проект {self.session_id[:8]}"
        self.description = session.description or ""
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
