import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    FetchedValue,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql import func


class Base(DeclarativeBase):
    """Базовый класс для всех моделей."""

    pass


class Session(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'archived')", name="ck_sessions_status"),
    )
    # Получаем вычисленный updated_at при flush, без неявного async I/O после commit.
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[str] = mapped_column(String, primary_key=True)
    status: Mapped[str] = mapped_column(String, default="active")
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
    )
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String)
    input_message: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    action: Mapped[str | None] = mapped_column(String, nullable=True)
    pending_question: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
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
        UniqueConstraint("run_id", "role", "sequence", name="uq_messages_run_role_sequence"),
        Index("ix_messages_session_created", "session_id", "created_at", "id"),
    )
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    session: Mapped["Session"] = relationship(back_populates="messages")
    run: Mapped["Run"] = relationship(back_populates="messages")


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
