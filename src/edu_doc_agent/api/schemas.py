"""
Pydantic-схемы данных для API.
Описывают форматы входящих запросов и исходящих ответов.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

ActionType = Literal["check", "generate", "qa"]
QuestionType = Literal["clarification", "missing_data", "confirmation"]
DocumentKind = Literal["input", "check_protocol", "corrected_document"]


class ProcessRequest(BaseModel):
    """Тело запроса на запуск обработки сессии."""

    message: str = Field(..., description="Текст запроса пользователя")
    action: ActionType | None = Field(
        default=None,
        description="Явный вид запроса без оркестратора (check, generate, qa)",
    )

    @field_validator("message")
    @classmethod
    def _validate_message(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Сообщение не должно содержать NUL-символы.")
        stripped = value.strip()
        if not stripped:
            raise ValueError("Сообщение не должно быть пустым.")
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

    type: QuestionType = Field(
        ..., description="Тип обращения (clarification, missing_data, confirmation)"
    )
    question: str = Field(..., description="Текст вопроса для пользователя")
    options: list[str] = Field(default_factory=list, description="Варианты ответа (кнопки)")
    change_id: str | None = Field(
        default=None,
        description="ID предлагаемого изменения (для confirmation)",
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
