"""
Data Access Layer (DAO).

Единый модуль для доступа ко всем данным системы.
Изолирует бизнес-логику от деталей реализации инфраструктуры.
Зоны ответственности:
- Реляционная БД: модели SQLAlchemy, миграции Alembic, управление сессиями.
- Векторный поиск: гибридный поиск по нормативам (pgvector).
- Файловое хранилище: интерфейс FileStorage (Docker Volume /storage, в будущем S3/MinIO).
- Каталог правил: чтение и парсинг YAML-файлов с правилами валидации.
- Checkpointer: предоставление пула асинхронных соединений для LangGraph.
"""

from edu_doc_agent.dao.documents import DocumentDAO, DocumentKind, OutputDocumentKind
from edu_doc_agent.dao.messages import MessageDAO, MessageRole
from edu_doc_agent.dao.models import (
    Base,
    Document,
    Message,
    RegulationDocument,
    RegulationFragment,
    Run,
    Session,
)
from edu_doc_agent.dao.regulations import RegulationDAO
from edu_doc_agent.dao.repositories import (
    ActiveRunConflictError,
    InvalidRunStateError,
    PendingQuestionMismatchError,
    ReconciledRun,
    ResumedRun,
    SessionAlreadyExistsError,
    SessionRunDAO,
    SessionSnapshot,
    SessionSummary,
)
from edu_doc_agent.dao.storage import (
    FileStorage,
    FileStorageError,
    InvalidStoragePathError,
    LocalFileStorage,
    StorageFileNotFoundError,
)

__all__ = [
    "ActiveRunConflictError",
    "Base",
    "Document",
    "DocumentDAO",
    "DocumentKind",
    "FileStorage",
    "FileStorageError",
    "InvalidRunStateError",
    "InvalidStoragePathError",
    "LocalFileStorage",
    "Message",
    "MessageDAO",
    "MessageRole",
    "OutputDocumentKind",
    "PendingQuestionMismatchError",
    "ReconciledRun",
    "RegulationDAO",
    "RegulationDocument",
    "RegulationFragment",
    "ResumedRun",
    "Run",
    "Session",
    "SessionAlreadyExistsError",
    "SessionRunDAO",
    "SessionSnapshot",
    "SessionSummary",
    "StorageFileNotFoundError",
]
