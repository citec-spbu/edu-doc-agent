import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    FetchedValue,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql import func


class Base(DeclarativeBase):
    """Базовый класс для всех моделей."""

    pass


class Session(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'archived', 'deleted')", name="ck_sessions_status"),
        CheckConstraint("NOT pinned OR status = 'active'", name="ck_sessions_pinned_active"),
    )
    # Получаем вычисленный updated_at при flush, без неявного async I/O после commit.
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String, primary_key=True)
    status: Mapped[str] = mapped_column(String, default="active")
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.clock_timestamp(),
        server_onupdate=FetchedValue(),
    )

    runs: Mapped[list["Run"]] = relationship(back_populates="session", cascade="all, delete-orphan")
    documents: Mapped[list["Document"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )
    messages: Mapped[list["Message"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'waiting_for_input', "
            "'completed', 'failed', 'cancelled')",
            name="ck_runs_status",
        ),
        CheckConstraint("reconcile_attempts >= 0", name="ck_runs_reconcile_attempts_nonnegative"),
        CheckConstraint("stream_attempt >= 0", name="ck_runs_stream_attempt_nonnegative"),
        CheckConstraint("resume_seq >= 0", name="ck_runs_resume_seq_nonnegative"),
        CheckConstraint(
            "action IS NULL OR action IN ('check', 'generate', 'qa')",
            name="ck_runs_action",
        ),
        Index(
            "uq_runs_active_session",
            "session_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running', 'waiting_for_input')"),
        ),
        Index(
            "ix_runs_retired_graph_threads",
            text("coalesce(last_workspace_cleanup_attempt_at, created_at)"),
            "id",
            postgresql_where=text("retired_graph_thread_ids IS NOT NULL"),
        ),
    )
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String)
    input_message: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    action: Mapped[str | None] = mapped_column(String, nullable=True)
    pending_question: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    graph_thread_id: Mapped[str | None] = mapped_column(Text)
    active_graph_thread_id: Mapped[str | None] = mapped_column(Text)
    retired_graph_thread_ids: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    last_workspace_cleanup_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    stream_attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    resume_seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reconcile_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Пока доставка не подтверждена, повторяем то же поколение без расхода лимита.
    reconcile_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    last_queue_check_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.clock_timestamp(),
        server_onupdate=FetchedValue(),
    )

    session: Mapped["Session"] = relationship(back_populates="runs")
    messages: Mapped[list["Message"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )

    @property
    def pending_question_with_id(self) -> dict[str, Any] | None:
        """Дополняет сохранённый до введения question_id вопрос стабильным идентификатором."""
        question = self.pending_question
        if question is None or "question_id" in question:
            return question
        question_id = uuid.uuid5(self.id, str(self.resume_seq))
        return {**question, "question_id": str(question_id)}


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant')", name="ck_messages_role"),
        CheckConstraint("sequence >= 0", name="ck_messages_sequence_nonnegative"),
        CheckConstraint(
            "run_id IS NOT NULL OR (role = 'user' AND sequence = 0)",
            name="ck_messages_detached_user",
        ),
        UniqueConstraint("run_id", "role", "sequence", name="uq_messages_run_role_sequence"),
        Index("ix_messages_session_created", "session_id", "created_at", "id"),
    )
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), nullable=True
    )
    role: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    submission_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    upload_receipts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    session: Mapped["Session"] = relationship(back_populates="messages")
    run: Mapped["Run | None"] = relationship(back_populates="messages")


class DocumentDeletion(Base):
    """Устойчивый запрет повторной регистрации удалённого артефакта.

    Нет FK на Document/Run/Session: очистка родителей не отменяет удаление.
    """

    __tablename__ = "document_deletions"

    storage_key: Mapped[str] = mapped_column(String, primary_key=True)
    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False, unique=True)
    accepted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="ck_documents_size_bytes_positive"),
        CheckConstraint(
            "kind IN ('input', 'check_protocol', 'corrected_document')",
            name="ck_documents_kind",
        ),
        Index("ix_documents_session_id", "session_id"),
        Index("ix_documents_session_run", "session_id", "run_id"),
    )
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", name="fk_documents_run_id_runs", ondelete="SET NULL"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(String, nullable=False, server_default="input")
    filename: Mapped[str] = mapped_column(String, nullable=False)
    content_type: Mapped[str] = mapped_column(String, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    storage_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    # Сохраняем ключ для повтора DELETE после сбоя хранилища или остановки API.
    deletion_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    doc_type: Mapped[str | None] = mapped_column(String, nullable=True)
    derived_from: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL"), nullable=True
    )
    # Первоначальный аргумент регистрации выхода, независимо от жизни исходника.
    # Не FK: используется для строгого сравнения повторов после ON DELETE SET NULL.
    registration_derived_from: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    session: Mapped["Session"] = relationship(back_populates="documents")


# --- Нормативы для RAG (ADR-0005) -----------------------------------------------------------

# Base.metadata.create_all() (тесты без миграций) создаёт и расширение, как миграция c4e8a1f37b20
event.listen(Base.metadata, "before_create", DDL("CREATE EXTENSION IF NOT EXISTS vector"))

EMBEDDING_DIM = 1024  # BGE-M3; другая модель — другая размерность и миграция колонки


class RegulationDocument(Base):
    """Загруженная редакция норматива: ФГОС, ОС СПбГУ, профстандарт.

    Пока хранится одна (текущая) редакция документа: загрузчик заменяет старую.
    """

    __tablename__ = "regulation_documents"
    __table_args__ = (
        CheckConstraint(
            "doc_type IN ('fgos', 'spbu_standard', 'prof_standard', 'federal_act')",
            name="ck_regulation_documents_doc_type",
        ),
        CheckConstraint(
            "level IS NULL OR level IN ('бакалавриат', 'магистратура', 'специалитет')",
            name="ck_regulation_documents_level",
        ),
    )

    doc_id: Mapped[str] = mapped_column(String, primary_key=True)  # «fgos-02.03.02»
    edition: Mapped[str] = mapped_column(String, primary_key=True)  # «808 ред. от 08.02.2021»
    doc_type: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String)
    approval_act: Mapped[str | None] = mapped_column(String, nullable=True)  # утверждающий акт
    direction_code: Mapped[str | None] = mapped_column(String, nullable=True)
    level: Mapped[str | None] = mapped_column(String, nullable=True)
    source_file: Mapped[str] = mapped_column(String)
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RegulationFragment(Base):
    """Фрагмент норматива: пункт, компетенция из пункта или строка перечня профстандартов.

    Длинный пункт хранится частями (`part`); склейка частей по порядку даёт текст дословно.
    """

    __tablename__ = "regulation_fragments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["doc_id", "edition"],
            ["regulation_documents.doc_id", "regulation_documents.edition"],
            ondelete="CASCADE",
            name="fk_regulation_fragments_document",
        ),
        CheckConstraint(
            "doc_type IN ('fgos', 'spbu_standard', 'prof_standard', 'federal_act')",
            name="ck_regulation_fragments_doc_type",
        ),
        CheckConstraint(
            "kind IN ('clause', 'competency', 'prof_standard_ref', 'prof_standard', "
            "'generalized_function', 'labor_function', 'direction')",
            name="ck_regulation_fragments_kind",
        ),
        CheckConstraint("part >= 0", name="ck_regulation_fragments_part_nonnegative"),
        Index("ix_regulation_fragments_doc", "doc_id", "edition"),
        Index("ix_regulation_fragments_tsv", "tsv", postgresql_using="gin"),
        Index("ix_regulation_fragments_codes", "codes", postgresql_using="gin"),
        # по embedding индекса нет: при сотнях–тысячах фрагментов точный перебор (ADR-0005)
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)  # «fgos-02.03.02:3.2:УК-1»
    edition: Mapped[str] = mapped_column(String, primary_key=True)
    part: Mapped[int] = mapped_column(Integer, primary_key=True, default=0, server_default="0")
    doc_type: Mapped[str] = mapped_column(String)
    doc_id: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    number: Mapped[str] = mapped_column(String)
    path: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(String)
    context: Mapped[str] = mapped_column(String, default="", server_default="")
    # умолчания строками: имя `text` в теле класса занято колонкой, sqlalchemy.text недоступен
    codes: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, server_default="{}")
    parent: Mapped[str | None] = mapped_column(String, nullable=True)
    category: Mapped[str | None] = mapped_column(String, nullable=True)  # категория / группа
    changed_by: Mapped[list[dict]] = mapped_column(JSONB, default=list, server_default="[]")
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIM))
    # генерирует PostgreSQL; при вставке не передаётся
    tsv: Mapped[str | None] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('russian', path || ' ' || context || ' ' || text)", persisted=True),
    )
