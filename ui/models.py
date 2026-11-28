"""Public API projections and local workspace state."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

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
class UserSubmission:
    """Local presentation of an input; never a server conversation record."""

    text: str
    filenames: tuple[str, ...] = ()
    notices: tuple[tuple[str, str], ...] = ()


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

    @property
    def active(self) -> bool:
        return self.run is not None and self.run.status in ACTIVE_STATUSES
