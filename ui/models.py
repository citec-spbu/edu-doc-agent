"""Backend-independent models used by the Streamlit prototype."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class MessageRole(StrEnum):
    """Author of a chat message."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class MessageKind(StrEnum):
    """Presentation type of a chat message."""

    TEXT = "text"
    CLARIFICATION = "clarification"
    REPORT = "report"


class RunStatus(StrEnum):
    """UI projection of the run state machine from backend architecture."""

    IDLE = "idle"
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_INPUT = "waiting_for_input"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class DocumentMetadata:
    """Metadata retained for an uploaded document; file bytes are not stored."""

    id: str
    name: str
    media_type: str
    size: int


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """One message in a project chat."""

    id: str
    role: MessageRole
    kind: MessageKind
    content: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    document_ids: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Project:
    """A concrete educational programme and its current working context."""

    id: str
    name: str
    description: str = ""
    messages: list[ChatMessage] = field(default_factory=list)
    documents: list[DocumentMetadata] = field(default_factory=list)
    run_status: RunStatus = RunStatus.IDLE
