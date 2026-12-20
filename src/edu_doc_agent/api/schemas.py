"""
Pydantic-схемы данных для API.
Описывают форматы входящих запросов и исходящих ответов.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from edu_doc_agent.api.validation import is_valid_session_id

ActionType = Literal["check", "generate", "qa"]
QuestionType = Literal["clarification", "missing_data", "confirmation"]
DocumentKind = Literal["input", "check_protocol", "corrected_document"]
SessionStatus = Literal["active", "archived", "deleted"]
MessageRole = Literal["user", "assistant"]


def _normalize_optional_text(value: str | None, *, max_length: int | None = None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("Строка не должна содержать NUL-символы.")
    stripped = value.strip()
    if max_length is not None and len(stripped) > max_length:
        raise ValueError(f"Длина поля не должна превышать {max_length} символов.")
    return stripped or None


class ProcessRequest(BaseModel):
    """Тело запроса на запуск обработки сессии."""

    message: str | None = Field(default=None, description="Текст запроса пользователя (legacy)")
    message_id: UUID | None = Field(default=None, description="ID сохранённой реплики")
    action: ActionType | None = Field(
        default=None,
        description="Явный вид запроса без оркестратора (check, generate, qa)",
    )

    @field_validator("message")
    @classmethod
    def _validate_message(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            raise ValueError("Сообщение не должно содержать NUL-символы.")
        if not value.strip():
            raise ValueError("Сообщение не должно быть пустым.")
        return value.strip()

    @model_validator(mode="after")
    def _require_one_source(self):
        if (self.message_id is None) == (self.message is None):
            raise ValueError("Укажите message или message_id.")
        return self


class ReplyRequest(BaseModel):
    """Тело запроса с ответом пользователя на вопрос графа (waiting_for_input)."""

    question_id: UUID = Field(..., description="Идентификатор вопроса из статуса запуска")
    answer: str = Field(..., description="Ответ пользователя на уточняющий вопрос")

    @field_validator("answer")
    @classmethod
    def _validate_answer(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Ответ не должен содержать NUL-символы.")
        stripped = value.strip()
        if not stripped:
            raise ValueError("Ответ не должен быть пустым.")
        return stripped


class ProcessResponse(BaseModel):
    """Схема ответа при успешной постановке задачи в очередь."""

    run_id: UUID = Field(..., description="Уникальный идентификатор текущего запуска (run_id)")
    session_id: str = Field(
        ..., description="Идентификатор диалога/сессии пользователя (thread_id)"
    )
    status: str = Field(default="queued", description="Статус задачи на момент ответа API")


class PendingQuestionResponse(BaseModel):
    """Уточняющий вопрос или запрос подтверждения от графа при waiting_for_input."""

    question_id: UUID = Field(..., description="Идентификатор вопроса для отправки ответа")
    type: QuestionType = Field(
        ..., description="Тип обращения (clarification, missing_data, confirmation)"
    )
    question: str = Field(..., description="Текст вопроса для пользователя")
    options: list[str] = Field(default_factory=list, description="Варианты ответа (кнопки)")
    change_id: str | None = Field(
        default=None,
        description="ID предлагаемого изменения (для confirmation)",
    )
    edits: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Группы правок в порядке нумерации (для confirmation)",
    )


class DocumentResponse(BaseModel):
    """Публичные метаданные документа сессии (без внутреннего storage_key)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(..., description="Уникальный идентификатор документа")
    session_id: str = Field(..., description="Идентификатор сессии")
    run_id: UUID | None = Field(
        default=None,
        description="ID запуска, создавшего выходной документ (None для загруженных пользователем)",
    )
    kind: DocumentKind = Field(
        default="input",
        description="Роль файла: input, check_protocol или corrected_document",
    )
    filename: str = Field(..., description="Исходное имя файла")
    content_type: str = Field(..., description="MIME-тип файла")
    size_bytes: int = Field(..., description="Размер файла в байтах")
    doc_type: str | None = Field(default=None, description="Тип документа ОП")
    derived_from: UUID | None = Field(
        default=None, description="ID исходного документа (для версионирования)"
    )
    created_at: datetime = Field(..., description="Время загрузки или формирования")


class RunStatusResponse(BaseModel):
    """Схема ответа с каноническим статусом и результатами запуска из PostgreSQL."""

    run_id: UUID = Field(..., description="Уникальный идентификатор запуска (run_id)")
    session_id: str = Field(
        ..., description="Идентификатор диалога/сессии пользователя (thread_id)"
    )
    status: str = Field(..., description="Канонический статус запуска в БД")
    cancel_requested_at: datetime | None = Field(
        default=None, description="Время принятия запроса на отмену"
    )
    question: PendingQuestionResponse | None = Field(
        default=None,
        description="Уточняющий вопрос графа (заполнен при status='waiting_for_input')",
    )
    reply: str | None = Field(
        default=None,
        description="Итоговый ответ ассистента (заполнен при status='completed')",
    )
    files: list[DocumentResponse] = Field(
        default_factory=list,
        description="Выходные документы, сформированные этим запуском",
    )
    error_message: str | None = Field(
        default=None,
        description="Безопасное описание ошибки (заполнено при status='failed')",
    )
    created_at: datetime = Field(..., description="Время создания запуска")
    updated_at: datetime = Field(..., description="Время последнего обновления статуса")


class DocumentListResponse(BaseModel):
    """Список документов сессии."""

    items: list[DocumentResponse] = Field(default_factory=list)


class CreateSessionRequest(BaseModel):
    """Тело запроса на создание новой сессии."""

    session_id: str | None = Field(
        default=None,
        description="Опциональный ID сессии (если не указан, генерируется сервером)",
    )
    title: str | None = Field(default=None, max_length=255, description="Название проекта/сессии")
    description: str | None = Field(default=None, description="Описание проекта/сессии")

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str | None) -> str | None:
        return _normalize_optional_text(value, max_length=255)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return _normalize_optional_text(value)

    @field_validator("session_id")
    @classmethod
    def _validate_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_valid_session_id(value):
            raise ValueError("Некорректный идентификатор сессии.")
        return value


class UpdateSessionRequest(BaseModel):
    """Тело запроса на обновление названия и описания сессии."""

    title: str | None = Field(default=None, max_length=255, description="Новое название проекта")
    description: str | None = Field(default=None, description="Новое описание проекта")
    pinned: bool | None = Field(default=None, description="Закрепить активный чат")

    @field_validator("pinned")
    @classmethod
    def _validate_pinned(cls, value: bool | None) -> bool | None:
        if value is None:
            raise ValueError("Значение pinned должно быть true или false.")
        return value

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = _normalize_optional_text(value, max_length=255)
        if normalized is None:
            raise ValueError("Название проекта не должно быть пустым.")
        return normalized

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return _normalize_optional_text(value)


class SessionResponse(BaseModel):
    """Метаданные созданной сессии."""

    session_id: str = Field(..., description="Уникальный идентификатор сессии")
    title: str | None = Field(default=None, description="Название проекта/сессии")
    description: str | None = Field(default=None, description="Описание проекта/сессии")
    status: SessionStatus = Field(..., description="Статус сессии (active или archived)")
    pinned: bool = False
    created_at: datetime = Field(..., description="Время создания сессии")
    updated_at: datetime = Field(..., description="Время последнего обновления сессии")


class SessionSummaryResponse(BaseModel):
    """Краткая карточка сессии для списка."""

    session_id: str = Field(..., description="Уникальный идентификатор сессии")
    title: str | None = Field(default=None, description="Название проекта/сессии")
    description: str | None = Field(default=None, description="Описание проекта/сессии")
    status: SessionStatus = Field(..., description="Статус сессии (active или archived)")
    pinned: bool = False
    created_at: datetime = Field(..., description="Время создания сессии")
    updated_at: datetime = Field(..., description="Время последнего обновления сессии")
    last_message_at: datetime | None = Field(
        default=None, description="Время последнего сообщения в диалоге"
    )
    last_run_status: str | None = Field(
        default=None,
        description="Статус активного или последнего запуска (None, если запусков не было)",
    )
    documents_count: int = Field(
        default=0,
        description="Количество доступных документов в сессии (без удаляемых)",
    )


class SessionListResponse(BaseModel):
    """Список сессий."""

    items: list[SessionSummaryResponse] = Field(default_factory=list)


class MessageResponse(BaseModel):
    """Сообщение из истории диалога сессии."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(..., description="Уникальный идентификатор сообщения")
    session_id: str = Field(..., description="Идентификатор сессии")
    run_id: UUID | None = Field(
        default=None, description="ID запуска, к которому относится сообщение"
    )
    role: MessageRole = Field(..., description="Автор сообщения (user или assistant)")
    content: str = Field(..., description="Текст сообщения")
    sequence: int = Field(..., description="Порядковый номер сообщения в рамках run и роли")
    created_at: datetime = Field(..., description="Время создания сообщения")
    attachments: list["MessageAttachment"] = Field(default_factory=list)


AttachmentItemStatus = Literal["unknown", "rejected", "skipped", "uploaded"]


class AttachmentItem(BaseModel):
    upload_id: UUID
    filename: str
    status: AttachmentItemStatus
    detail: str | None = None
    document_id: UUID | None = None


class AttachmentItemInput(BaseModel):
    upload_id: UUID
    filename: str
    status: Literal["unknown", "rejected", "skipped"]
    detail: str | None = None

    @field_validator("filename", "detail")
    @classmethod
    def _validate_attachment_text(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("Текст вложения не должен содержать NUL-символы.")
        return value


class MessageAttachmentInput(BaseModel):
    attachment_id: UUID
    filename: str
    kind: Literal["file", "zip"]
    items: list[AttachmentItemInput] = Field(default_factory=list)

    @field_validator("filename")
    @classmethod
    def _validate_attachment_filename(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Имя вложения не должно содержать NUL-символы.")
        return value


class MessageAttachment(BaseModel):
    attachment_id: UUID
    filename: str
    kind: Literal["file", "zip"]
    items: list[AttachmentItem] = Field(default_factory=list)


class MessageSubmissionRequest(BaseModel):
    message_id: UUID
    content: str
    attachments: list[MessageAttachmentInput] = Field(default_factory=list)

    @field_validator("content")
    @classmethod
    def _validate_content(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Сообщение не должно содержать NUL-символы.")
        return value

    @model_validator(mode="after")
    def _require_content_or_attachments(self):
        if not self.content.strip() and not self.attachments:
            raise ValueError("Нужен текст или хотя бы одно вложение.")
        return self


class AttachmentUpdateRequest(BaseModel):
    attachments: list[MessageAttachmentInput]


class SessionSnapshotResponse(BaseModel):
    """Полный агрегированный снимок состояния сессии."""

    session_id: str = Field(..., description="Уникальный идентификатор сессии")
    title: str | None = Field(default=None, description="Название проекта/сессии")
    description: str | None = Field(default=None, description="Описание проекта/сессии")
    status: SessionStatus = Field(..., description="Статус сессии (active или archived)")
    pinned: bool = False
    created_at: datetime = Field(..., description="Время создания сессии")
    updated_at: datetime = Field(..., description="Время последнего обновления сессии")
    active_run: RunStatusResponse | None = Field(
        default=None,
        description="Текущий активный запуск (queued, running, waiting_for_input) или None",
    )
    last_run: RunStatusResponse | None = Field(
        default=None,
        description="Последний завершённый запуск (заполнен, только если нет active_run)",
    )
    messages: list[MessageResponse] = Field(
        default_factory=list,
        description="История диалога по возрастанию времени",
    )
    documents: list[DocumentResponse] = Field(
        default_factory=list,
        description="Список входных и выходных документов сессии (исключая удалённые)",
    )
