"""Типизированные результаты выполнения бизнес-функции (графа) в SessionRunner."""

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from edu_doc_agent.dao.documents import OutputDocumentKind

QuestionType = Literal["clarification", "missing_data", "confirmation"]
_VALID_OUTPUT_KINDS = frozenset({"check_protocol", "corrected_document"})
_VALID_QUESTION_TYPES = frozenset({"clarification", "missing_data", "confirmation"})


@dataclass(frozen=True)
class OutputFileSpec:
    """Метаданные выходного файла, уже сохранённого в FileStorage, для регистрации в БД."""

    filename: str
    content_type: str
    size_bytes: int
    storage_key: str
    kind: OutputDocumentKind
    doc_id: UUID | None = None
    doc_type: str | None = None
    derived_from: UUID | None = None

    def __post_init__(self) -> None:
        if self.kind not in _VALID_OUTPUT_KINDS:
            raise ValueError(f"Unsupported output document kind: {self.kind!r}")
        if self.size_bytes <= 0:
            raise ValueError("OutputFileSpec.size_bytes must be positive")


@dataclass(frozen=True)
class PendingQuestion:
    """Уточняющий вопрос или запрос подтверждения от графа при паузе waiting_for_input."""

    type: QuestionType
    question: str
    options: tuple[str, ...] = ()
    change_id: str | None = None
    edits: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.type not in _VALID_QUESTION_TYPES:
            raise ValueError(f"Unsupported question type: {self.type!r}")
        if not self.question or not self.question.strip() or "\x00" in self.question:
            raise ValueError("PendingQuestion.question must be a non-empty string without NUL")

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "type": self.type,
            "question": self.question,
            "options": list(self.options),
            "change_id": self.change_id,
        }
        if self.edits:
            payload["edits"] = list(self.edits)
        return payload


@dataclass(frozen=True)
class CompletedOutcome:
    """Граф успешно завершил работу."""

    reply: str | None = None
    files: tuple[OutputFileSpec, ...] = field(default_factory=tuple)
    kind: Literal["completed"] = "completed"
    graph_thread_id: str | None = None
    stream_message_id: str | None = None


@dataclass(frozen=True)
class WaitingForInputOutcome:
    """Граф приостановился (interrupt) и ждёт ответа пользователя."""

    question: PendingQuestion
    files: tuple[OutputFileSpec, ...] = field(default_factory=tuple)
    kind: Literal["waiting_for_input"] = "waiting_for_input"
    graph_thread_id: str | None = None
    stream_message_id: str | None = None


RunOutcome = CompletedOutcome | WaitingForInputOutcome


def completed(
    reply: str | None = None,
    files: tuple[OutputFileSpec, ...] | list[OutputFileSpec] = (),
) -> CompletedOutcome:
    """Хелпер для создания результата completed."""
    return CompletedOutcome(reply=reply, files=tuple(files))


def waiting_for_input(
    question: PendingQuestion,
    files: tuple[OutputFileSpec, ...] | list[OutputFileSpec] = (),
) -> WaitingForInputOutcome:
    """Хелпер для создания результата waiting_for_input."""
    return WaitingForInputOutcome(question=question, files=tuple(files))
