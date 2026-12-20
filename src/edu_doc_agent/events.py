"""Контракт событий прогресса запуска для orchestration, worker и API (SSE)."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

StageCode = Literal[
    "queued",
    "ingest",
    "orchestrator",
    "check_select",
    "check_code",
    "check_llm",
    "review",
    "check_assemble",
    "generate",
    "confirm",
    "apply_change",
    "qa",
    "report",
]

TerminalEventType = Literal["done", "waiting_for_input", "failed", "cancelled"]
MessageKind = Literal["qa", "report", "clarification", "missing_data", "confirmation", "error"]

STAGE_LABELS: dict[StageCode, str] = {
    "queued": "Задача в очереди…",
    "ingest": "Разбираю документы…",
    "orchestrator": "Анализирую запрос…",
    "check_select": "Подбираю правила проверки…",
    "check_code": "Выполняю формальные проверки…",
    "check_llm": "Проверяю содержание документов…",
    "review": "Перепроверяю найденные нарушения…",
    "check_assemble": "Собираю результаты проверки…",
    "generate": "Готовлю правки документов…",
    "confirm": "Подготавливаю изменения к подтверждению…",
    "apply_change": "Применяю подтверждённые правки…",
    "qa": "Ищу ответ в документах и нормативах…",
    "report": "Формирую итоговый протокол…",
}

DEFAULT_SAFE_ERROR_MESSAGE = "Внутренняя ошибка при обработке задачи."


class StageEvent(BaseModel):
    """Смена этапа выполнения графа."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["stage"] = "stage"
    stage: StageCode
    label: str = Field(min_length=1, max_length=200)
    current: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, ge=1)


class MessageStartEvent(BaseModel):
    """Начало сообщения заменяет ранее показанный текст."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["message_start"] = "message_start"
    message_id: str = Field(min_length=1)
    kind: MessageKind


class TokenEvent(BaseModel):
    """Потоковый фрагмент итогового ответа пользователю."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["token"] = "token"
    message_id: str = Field(min_length=1)
    delta: str = Field(min_length=1)


class TerminalEvent(BaseModel):
    """Терминальное событие, закрывающее SSE-поток."""

    model_config = ConfigDict(extra="forbid")

    type: TerminalEventType
    error_message: str | None = Field(default=None, max_length=500)


RunEvent = Annotated[
    StageEvent | MessageStartEvent | TokenEvent | TerminalEvent, Field(discriminator="type")
]


class RunEventEnvelope(BaseModel):
    """Транспортная обёртка для Redis Pub/Sub с fencing-метаданными."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    resume_seq: int = Field(ge=0)
    generation: int = Field(ge=0)
    attempt: int = Field(ge=0)
    seq: int = Field(ge=1)
    event: RunEvent


class RunStreamState(BaseModel):
    """Краткоживущий буфер состояния в Redis для переподключения клиента."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    resume_seq: int = Field(ge=0)
    generation: int = Field(ge=0)
    attempt: int = Field(ge=0)
    last_seq: int = Field(default=0, ge=0)
    stage: StageEvent | None = None
    message_start: MessageStartEvent | None = None
    reply_buffer: str = ""
    terminal: TerminalEvent | None = None


def make_stage_event(
    stage: StageCode,
    *,
    label: str | None = None,
    current: int | None = None,
    total: int | None = None,
) -> StageEvent:
    """Создаёт безопасное событие этапа с человекочитаемой подписью."""
    text = (label or STAGE_LABELS[stage]).replace("\x00", "").strip()
    if current is not None and total is not None:
        text = f"{text.rstrip('…')} ({current}/{total})"
    return StageEvent(stage=stage, label=text, current=current, total=total)


def make_terminal_event(
    event_type: TerminalEventType,
    *,
    error_message: str | None = None,
) -> TerminalEvent:
    """Создаёт терминальное событие; ошибка допускается только для failed."""
    safe_error: str | None = None
    if event_type == "failed":
        cleaned = (error_message or "").replace("\x00", "").strip()
        safe_error = cleaned[:500] if cleaned else DEFAULT_SAFE_ERROR_MESSAGE
    return TerminalEvent(type=event_type, error_message=safe_error)


def run_events_channel(run_id: UUID | str) -> str:
    """Имя Redis Pub/Sub канала для событий запуска."""
    return f"run:{run_id}:events"


def run_stream_state_key(run_id: UUID | str) -> str:
    """Ключ Redis для краткоживущего буфера переподключения."""
    return f"run:{run_id}:stream_state"


_DB_STATUS_TO_TERMINAL: dict[str, TerminalEventType] = {
    "completed": "done",
    "waiting_for_input": "waiting_for_input",
    "failed": "failed",
    "cancelled": "cancelled",
}


def terminal_for_run(status: str, error_message: str | None) -> TerminalEvent | None:
    event_type = _DB_STATUS_TO_TERMINAL.get(status)
    if event_type is None:
        return None
    return make_terminal_event(event_type, error_message=error_message)
