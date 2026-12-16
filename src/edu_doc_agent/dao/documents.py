"""Репозиторий для управления метаданными документов сессии в PostgreSQL."""

from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import func

from edu_doc_agent.dao.chat_state import (
    SessionReadOnlyError,
    SessionUnavailableError,
    SubmissionConflictError,
    SubmissionNotFoundError,
    get_submission,
)
from edu_doc_agent.dao.chat_state import (
    lock_session as lock_chat_session,
)
from edu_doc_agent.dao.database import async_session_maker
from edu_doc_agent.dao.models import Document, DocumentDeletion, Message, Run, Session
from edu_doc_agent.dao.repositories import ActiveRunConflictError

ACTIVE_RUN_STATUSES = ("queued", "running", "waiting_for_input")
DocumentKind = Literal["input", "check_protocol", "corrected_document"]
OutputDocumentKind = Literal["check_protocol", "corrected_document"]
_OUTPUT_DOCUMENT_KINDS = frozenset({"check_protocol", "corrected_document"})


class DocumentCreateRolledBackError(Exception):
    """Создание не дошло до COMMIT; rollback подтверждён, файл можно удалить."""


class DocumentDAO:
    """Короткоживущие операции БД для документов в рамках сессии."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = async_session_maker,
    ) -> None:
        self._session_factory = session_factory

    async def create_document(
        self,
        *,
        session_id: str,
        doc_id: UUID,
        filename: str,
        content_type: str,
        size_bytes: int,
        storage_key: str,
        doc_type: str | None = None,
        derived_from: UUID | None = None,
        message_id: UUID | None = None,
        upload_id: UUID | None = None,
        content_digest: str | None = None,
    ) -> Document:
        """Сохраняет документ и подтверждение загрузки в одной транзакции.

        Ошибки чата/отправки и DocumentCreateRolledBackError разрешают компенсацию.
        Любая другая ошибка может означать потерянное подтверждение COMMIT.
        """
        linked = message_id is not None and upload_id is not None
        if linked != (content_digest is not None) or (message_id is None) != (upload_id is None):
            raise SubmissionConflictError("Upload requires message ID, upload ID and file digest")
        async with self._session_factory() as db:
            doc = Document(
                id=doc_id,
                session_id=session_id,
                kind="input",
                filename=filename,
                content_type=content_type,
                size_bytes=size_bytes,
                storage_key=storage_key,
                doc_type=doc_type,
                derived_from=derived_from,
            )
            try:
                await lock_chat_session(db, session_id, create=not linked)
                if message_id is not None and upload_id is not None and content_digest is not None:
                    submission = await get_submission(db, session_id, message_id)
                    canonical = await self._save_submission_upload(
                        db, submission, str(upload_id), content_digest, doc
                    )
                    if canonical is not doc:
                        return canonical
                    await db.flush()
                else:
                    db.add(doc)
                    await db.flush()
            except (
                SessionReadOnlyError,
                SessionUnavailableError,
                SubmissionConflictError,
                SubmissionNotFoundError,
            ):
                await db.rollback()
                raise
            except Exception as exc:
                await db.rollback()
                raise DocumentCreateRolledBackError("Document creation rolled back") from exc
            # Ошибку COMMIT нельзя превращать в подтверждённый отказ даже
            # после успешного rollback(): сервер мог уже зафиксировать INSERT.
            await db.commit()
            return doc

    @staticmethod
    async def _save_submission_upload(
        db: AsyncSession, message: Message, upload_id: str, digest: str, doc: Document
    ) -> Document:
        attachments = [
            {**entry, "items": [dict(item) for item in entry["items"]]}
            for entry in message.attachments
        ]
        item = next(
            (
                item
                for entry in attachments
                for item in entry["items"]
                if item["upload_id"] == upload_id
            ),
            None,
        )
        if item is None:
            raise SubmissionNotFoundError(upload_id)
        expected_filename = item["filename"].replace("\\", "/").rsplit("/", 1)[-1].strip()
        if doc.filename != expected_filename:
            raise SubmissionConflictError("Upload filename conflicts with the attachment")
        metadata = {
            "filename": doc.filename,
            "content_type": doc.content_type,
            "size_bytes": doc.size_bytes,
            "doc_type": doc.doc_type,
            "derived_from": str(doc.derived_from) if doc.derived_from else None,
        }
        receipt = message.upload_receipts.get(upload_id)
        if receipt is not None:
            if receipt["digest"] != digest or receipt["metadata"] != metadata:
                raise SubmissionConflictError("Upload conflicts with the confirmed request")
            document_id = UUID(item["document_id"])
            existing = await db.get(Document, document_id)
            if existing is not None:
                return existing
            # Явное удаление документа не отменяет исторический исход загрузки.
            return Document(
                id=document_id,
                session_id=message.session_id,
                kind="input",
                storage_key=receipt["storage_key"],
                created_at=datetime.fromisoformat(receipt["created_at"]),
                filename=doc.filename,
                content_type=doc.content_type,
                size_bytes=doc.size_bytes,
                doc_type=doc.doc_type,
                derived_from=doc.derived_from,
            )
        if message.run_id is not None:
            raise SubmissionConflictError("Submission processing has already started")

        db.add(doc)
        await db.flush()
        item.update(status="uploaded", document_id=str(doc.id), detail=None)
        message.attachments = attachments
        message.upload_receipts = {
            **message.upload_receipts,
            upload_id: {
                "digest": digest,
                "metadata": metadata,
                "storage_key": doc.storage_key,
                "created_at": doc.created_at.isoformat(),
            },
        }
        return doc

    async def register_output_document(
        self,
        *,
        session_id: str,
        run_id: UUID,
        filename: str,
        content_type: str,
        size_bytes: int,
        storage_key: str,
        kind: OutputDocumentKind,
        doc_id: UUID | None = None,
        doc_type: str | None = None,
        derived_from: UUID | None = None,
    ) -> Document:
        """Идемпотентно регистрирует выходной артефакт графа, сохранённый в FileStorage."""
        async with self._session_factory() as db:
            doc = await self.register_output_document_in_session(
                db,
                session_id=session_id,
                run_id=run_id,
                filename=filename,
                content_type=content_type,
                size_bytes=size_bytes,
                storage_key=storage_key,
                kind=kind,
                doc_id=doc_id,
                doc_type=doc_type,
                derived_from=derived_from,
            )
            await db.commit()
            return doc

    @staticmethod
    async def register_output_document_in_session(
        db: AsyncSession,
        *,
        session_id: str,
        run_id: UUID,
        filename: str,
        content_type: str,
        size_bytes: int,
        storage_key: str,
        kind: OutputDocumentKind,
        doc_id: UUID | None = None,
        doc_type: str | None = None,
        derived_from: UUID | None = None,
        lock_session: bool = True,
    ) -> Document:
        """Регистрирует выходной артефакт в уже открытой транзакции без commit()."""
        if kind not in _OUTPUT_DOCUMENT_KINDS:
            raise ValueError(f"Unsupported output document kind: {kind!r}")
        if size_bytes <= 0:
            raise ValueError("Document size_bytes must be positive")

        actual_doc_id = doc_id or uuid4()
        if lock_session:
            try:
                await lock_chat_session(db, session_id)
            except (SessionUnavailableError, SessionReadOnlyError) as exc:
                raise ValueError("Output document session is not active") from exc
        run = await db.scalar(
            select(Run.id)
            .where(Run.id == run_id, Run.session_id == session_id)
            .with_for_update(read=True)
        )
        if run is None:
            raise ValueError("Output document run does not belong to the session")
        deletion_stmt = (
            select(DocumentDeletion.storage_key)
            .where(
                or_(
                    DocumentDeletion.storage_key == storage_key,
                    DocumentDeletion.document_id == actual_doc_id,
                )
            )
            .limit(1)
        )
        if await db.scalar(deletion_stmt) is not None:
            raise ValueError("Output document deletion is pending or completed")
        existing_stmt = (
            select(Document).where(Document.storage_key == storage_key).with_for_update()
        )
        existing = await db.scalar(existing_stmt)
        if existing is None:
            stmt = (
                pg_insert(Document)
                .values(
                    id=actual_doc_id,
                    session_id=session_id,
                    run_id=run_id,
                    kind=kind,
                    filename=filename,
                    content_type=content_type,
                    size_bytes=size_bytes,
                    storage_key=storage_key,
                    doc_type=doc_type,
                    derived_from=derived_from,
                    registration_derived_from=derived_from,
                )
                .on_conflict_do_nothing(index_elements=[Document.storage_key])
            )
            await db.execute(stmt)
            existing = await db.scalar(existing_stmt)
        if existing is None:
            raise RuntimeError(f"Failed to register output document: storage_key={storage_key}")
        if existing.session_id != session_id or existing.run_id != run_id:
            raise ValueError(
                "Storage key is already registered for another session or run: "
                f"storage_key={storage_key}"
            )
        if existing.deletion_pending:
            raise ValueError("Output document deletion is pending")
        if await db.scalar(deletion_stmt) is not None:
            raise ValueError("Output document deletion is pending or completed")
        metadata = {
            "filename": filename,
            "content_type": content_type,
            "size_bytes": size_bytes,
            "kind": kind,
            "doc_type": doc_type,
            "registration_derived_from": derived_from,
        }
        if doc_id is not None:
            metadata["id"] = doc_id
        if any(getattr(existing, field) != value for field, value in metadata.items()):
            raise ValueError("Output document registration metadata conflict")
        return existing

    async def list_by_session(self, session_id: str) -> list[Document]:
        """Возвращает доступный пакет сессии без логически удалённых документов."""
        async with self._session_factory() as db:
            stmt = (
                select(Session.status, Document)
                .join_from(
                    Session,
                    Document,
                    (Document.session_id == Session.id) & Document.deletion_pending.is_(False),
                    isouter=True,
                )
                .where(Session.id == session_id)
                .order_by(Document.created_at.asc(), Document.id.asc())
            )
            result = await db.execute(stmt)
            rows = result.all()
            if rows and rows[0][0] == "deleted":
                raise SessionUnavailableError(session_id)
            return [doc for _, doc in rows if doc is not None]

    async def list_by_run(
        self,
        session_id: str,
        run_id: UUID,
        *,
        output_only: bool = True,
    ) -> list[Document]:
        """Возвращает доступные документы, созданные в рамках указанного run."""
        conditions = [
            Document.session_id == session_id,
            Document.run_id == run_id,
            Document.deletion_pending.is_(False),
        ]
        if output_only:
            conditions.append(Document.kind != "input")
        async with self._session_factory() as db:
            stmt = (
                select(Document)
                .join(Session, Session.id == Document.session_id)
                .where(*conditions, Session.status != "deleted")
                .order_by(Document.created_at.asc(), Document.id.asc())
            )
            result = await db.execute(stmt)
            return list(result.scalars().all())

    async def get_document(self, session_id: str, doc_id: UUID) -> Document | None:
        """Публичное чтение по паре (session_id, doc_id), без удаляемых документов."""
        async with self._session_factory() as db:
            stmt = (
                select(Document)
                .join(Session, Session.id == Document.session_id)
                .where(
                    Document.id == doc_id,
                    Document.session_id == session_id,
                    Document.deletion_pending.is_(False),
                    Session.status != "deleted",
                )
            )
            result = await db.execute(stmt)
            return result.scalar_one_or_none()

    async def get_document_for_cleanup(self, session_id: str, doc_id: UUID) -> Document | None:
        """Служебное чтение незавершённого удаления; публичный GET его не использует."""
        async with self._session_factory() as db:
            return await db.scalar(
                select(Document).where(
                    Document.id == doc_id,
                    Document.session_id == session_id,
                    Document.deletion_pending.is_(True),
                )
            )

    async def get_document_for_reconciliation(
        self, session_id: str, doc_id: UUID
    ) -> Document | None:
        """Служебное чтение исхода POST, включая логически удалённые строки.

        Только найденная строка подтверждает фиксацию. None не доказывает откат.
        """
        async with self._session_factory() as db:
            return await db.scalar(
                select(Document).where(
                    Document.id == doc_id,
                    Document.session_id == session_id,
                )
            )

    async def delete_document(self, session_id: str, doc_id: UUID) -> str | None:
        """Логически удаляет документ и возвращает ключ для очистки хранилища.

        COMMIT deletion_pending под FOR UPDATE Session — единственный момент
        удаления. Вставка Run берёт конфликтующую FK-блокировку этой же Session:
        если Run выиграл, первый DELETE получает ActiveRunConflictError без правок.
        Уже принятое удаление повторяется с тем же ключом независимо от новых Run.
        Файловый I/O выполняется после завершения этой транзакции.
        """
        async with self._session_factory() as db:
            try:
                await lock_chat_session(db, session_id)
            except SessionUnavailableError:
                return None

            doc = await db.scalar(
                select(Document).where(Document.id == doc_id, Document.session_id == session_id)
            )
            if doc is None:
                return None
            if not doc.deletion_pending:
                active_run_stmt = (
                    select(Run.id)
                    .where(Run.session_id == session_id, Run.status.in_(ACTIVE_RUN_STATUSES))
                    .limit(1)
                )
                if (await db.execute(active_run_stmt)).scalar_one_or_none() is not None:
                    raise ActiveRunConflictError(session_id)

                # Сохраняем событие принятия удаления до исчезновения документа.
                # Session уже заблокирована; повтор DELETE и очистка не создают
                # новую активность. created_at сохраняет максимум и при сдвиге часов.
                await db.execute(
                    update(Session)
                    .where(Session.id == session_id)
                    .values(
                        updated_at=func.greatest(
                            Session.updated_at, doc.created_at, func.clock_timestamp()
                        )
                    )
                )

            doc.deletion_pending = True
            await self._record_deletion(db, doc)
            storage_key = doc.storage_key
            await db.commit()
            return storage_key

    async def complete_document_deletion(
        self, session_id: str, doc_id: UUID, *, storage_key: str
    ) -> None:
        """Подтверждает удаление метаданных после успешной очистки хранилища.

        Решение уже принято в delete_document: новый Run не может его отменить.
        Если другой DELETE завершил очистку, подтверждение ничего не делает.
        """
        async with self._session_factory() as db:
            # Регистрация не должна пройти между проверкой запрета и очисткой.
            await db.execute(select(Session.id).where(Session.id == session_id).with_for_update())
            doc = await db.scalar(
                select(Document).where(Document.id == doc_id, Document.session_id == session_id)
            )
            if doc is not None:
                if not doc.deletion_pending or doc.storage_key != storage_key:
                    raise RuntimeError("Document deletion was not prepared for this storage key")
                # Поддерживаем и служебно созданные pending-строки без маркера.
                await self._record_deletion(db, doc)
            delete_stmt = delete(Document).where(
                Document.id == doc_id,
                Document.session_id == session_id,
                Document.storage_key == storage_key,
                Document.deletion_pending.is_(True),
            )
            await db.execute(delete_stmt)
            remaining = await db.scalar(
                select(Document.id).where(Document.id == doc_id, Document.session_id == session_id)
            )
            if remaining is not None:
                raise RuntimeError("Document deletion was not prepared for this storage key")
            await db.commit()

    @staticmethod
    async def _record_deletion(db: AsyncSession, doc: Document) -> None:
        await db.execute(
            pg_insert(DocumentDeletion)
            .values(storage_key=doc.storage_key, document_id=doc.id)
            .on_conflict_do_nothing(index_elements=[DocumentDeletion.storage_key])
        )
