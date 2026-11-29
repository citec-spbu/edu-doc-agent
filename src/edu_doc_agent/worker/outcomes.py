"""Типизированные результаты выполнения бизнес-функции (графа) в SessionRunner."""

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from edu_doc_agent.dao.documents import OutputDocumentKind

QuestionType = Literal["clarification", "missing_data", "confirmation"]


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


@dataclass(frozen=True)
class PendingQuestion:
    """Уточняющий вопрос или запрос подтверждения от графа при паузе waiting_for_input."""

    type: QuestionType
    question: str
    options: tuple[str, ...] = ()
    change_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "question": self.question,
            "options": list(self.options),
            "change_id": self.change_id,
        }


@dataclass(frozen=True)
class CompletedOutcome:
    """Граф успешно завершил работу."""

    reply: str | None = None
    files: tuple[OutputFileSpec, ...] = field(default_factory=tuple)
    kind: Literal["completed"] = "completed"


@dataclass(frozen=True)
class WaitingForInputOutcome:
    """Граф приостановился (interrupt) и ждёт ответа пользователя."""

    question: PendingQuestion
    kind: Literal["waiting_for_input"] = "waiting_for_input"


RunOutcome = CompletedOutcome | WaitingForInputOutcome


def completed(
    reply: str | None = None,
    files: tuple[OutputFileSpec, ...] | list[OutputFileSpec] = (),
) -> CompletedOutcome:
    """Хелпер для создания результата completed."""
    return CompletedOutcome(reply=reply, files=tuple(files))


def waiting_for_input(question: PendingQuestion) -> WaitingForInputOutcome:
    """Хелпер для создания результата waiting_for_input."""
    return WaitingForInputOutcome(question=question)
