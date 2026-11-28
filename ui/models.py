"""Public API projections and local workspace state."""

from dataclasses import dataclass, field
from datetime import datetime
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


class Run(BaseModel):
    run_id: str
    session_id: str
    status: RunStatus
    created_at: datetime | None = None
    updated_at: datetime | None = None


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


@dataclass
class Project:
    """Labels are local; only session_id addresses the server."""

    session_id: str
    name: str
    description: str = ""
    documents: list[Document] = field(default_factory=list)
    documents_loaded: bool = False
    run_id: str | None = None
    run: Run | None = None
    run_uncertain: bool = False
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

    @property
    def active(self) -> bool:
        return self.run is not None and self.run.status in ACTIVE_STATUSES
