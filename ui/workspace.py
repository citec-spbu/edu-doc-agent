"""Workspace operations keep last confirmed state on failed reads."""

from collections.abc import Callable, Iterable, Sequence
from uuid import uuid4

if __package__:
    from .api_client import APIClient, APIError
    from .archives import ArchiveError, short_filename, unpack_zip, unsupported_warning
    from .models import (
        DeleteOutcome,
        DeleteReport,
        Document,
        Message,
        Project,
        RunStatus,
        Snapshot,
        UploadOutcome,
        UploadReport,
    )
else:
    from api_client import APIClient, APIError
    from archives import ArchiveError, short_filename, unpack_zip, unsupported_warning
    from models import (
        DeleteOutcome,
        DeleteReport,
        Document,
        Message,
        Project,
        RunStatus,
        Snapshot,
        UploadOutcome,
        UploadReport,
    )

UNKNOWN_UPLOAD = (
    "Исход загрузки не подтверждён: файл мог сохраниться. Обновите список перед "
    "ручным повтором; отсутствие файла не доказывает откат операции."
)
UNKNOWN_RUN = (
    "Исход нового запуска неизвестен. Откройте проект заново, чтобы проверить его состояние."
)


def refresh_documents(project: Project, api: APIClient) -> None:
    _set_documents(project, api.documents(project.session_id))


def _set_documents(project: Project, documents: list[Document]) -> None:
    # A document GET can reveal a successful upload whose POST response was lost.
    # Snapshot and list responses can overlap; IDs are the stable identity.
    unique_documents = list({doc.id: doc for doc in documents}.values())
    for doc in unique_documents:
        project.record_activity(doc.created_at)
    project.documents = unique_documents
    project.outputs = [doc for doc in unique_documents if doc.kind != "input"]
    project.documents_loaded = True
    document_ids = {doc.id for doc in project.documents}
    project.selected_documents.intersection_update(document_ids)
    project.selection_revision += 1
    project.downloads = {
        key: value for key, value in project.downloads.items() if key in document_ids
    }


def upload_files(
    project: Project, api: APIClient, files: Iterable[tuple[str, bytes, str]], doc_type: str = ""
) -> None:
    project.notices.clear()
    report = UploadReport()
    project.last_upload = report
    for filename, content, content_type in files:
        batch = [(filename, content, content_type)]
        if filename.lower().endswith(".zip"):
            try:
                archive = unpack_zip(content)
            except ArchiveError as exc:
                notice = ("error", f"ZIP «{short_filename(filename)}»: {exc}")
                project.notices.append(notice)
                report.notices.append(notice)
                report.items.append(UploadOutcome(filename, "not_sent", str(exc)))
                continue
            batch = archive.files
            if archive.unsupported:
                notice = ("warning", unsupported_warning(filename, archive.unsupported))
                project.notices.append(notice)
                report.notices.append(notice)
                report.items.extend(
                    UploadOutcome(name, "not_sent", "Неподдерживаемый формат")
                    for name in archive.unsupported
                )
            elif not batch:
                notice = ("warning", f"ZIP «{short_filename(filename)}» пуст.")
                project.notices.append(notice)
                report.notices.append(notice)
        for name, data, media_type in batch:
            report.items.append(_upload_document(project, api, name, data, media_type, doc_type))
    project.upload_epoch += 1
    try:
        refresh_documents(project, api)
    except APIError as exc:
        notice = ("error", f"Список не обновлён: {exc}")
        project.notices.append(notice)
        report.notices.append(notice)


def _upload_document(
    project: Project,
    api: APIClient,
    filename: str,
    content: bytes,
    content_type: str,
    doc_type: str,
) -> UploadOutcome:
    try:
        doc = api.upload(project.session_id, filename, content, content_type, doc_type)
        project.record_activity(doc.created_at)
        project.notices.append(("success", f"Загружен {doc.filename}"))
        return UploadOutcome(filename, "confirmed")
    except APIError as exc:
        project.notices.append(("error", f"{filename}: {exc} {UNKNOWN_UPLOAD}"))
        return UploadOutcome(filename, "unconfirmed", str(exc))


def _delete_once(project: Project, api: APIClient, doc_id: str, filename: str) -> DeleteOutcome:
    # Retain identity even when the server has already hidden the document.
    project.pending_deletes[doc_id] = filename
    try:
        api.delete(project.session_id, doc_id)
    except APIError as exc:
        return DeleteOutcome(doc_id, filename, False, str(exc))
    else:
        del project.pending_deletes[doc_id]
        project.downloads.pop(doc_id, None)
        project.selected_documents.discard(doc_id)
        return DeleteOutcome(doc_id, filename, True)


def delete_document(project: Project, api: APIClient, doc_id: str, filename: str) -> bool:
    result = _delete_once(project, api, doc_id, filename)
    if project.last_deletion:
        project.last_deletion.items = [
            result if item.doc_id == doc_id else item for item in project.last_deletion.items
        ]
    if result.confirmed:
        project.selection_mode = False
        project.selected_documents.clear()
        project.selection_revision += 1
    if not result.confirmed:
        project.notices = [
            (
                "error",
                f"{result.detail} Удаление не подтверждено. "
                "Документ может быть скрыт, а очистка ещё не завершена. "
                "Известный ID сохранён для ручного повтора.",
            )
        ]
    else:
        project.notices.clear()
    try:
        refresh_documents(project, api)
    except APIError as exc:
        project.notices.append(("error", f"Список не обновлён: {exc}"))
    return result.confirmed


def delete_documents(
    project: Project,
    api: APIClient,
    documents: Sequence[tuple[str, str]],
    progress: Callable[[int, int, str], None] | None = None,
) -> DeleteReport | None:
    if project.active:
        project.notices = [("warning", "Дождитесь завершения запуска")]
        return None
    report = DeleteReport()
    project.last_deletion = report
    project.notices.clear()
    # Snapshot identities before any refresh can hide an accepted deletion.
    for index, (doc_id, filename) in enumerate(documents):
        if progress:
            progress(index, len(documents), filename)
        report.items.append(_delete_once(project, api, doc_id, filename))
        if progress:
            progress(index + 1, len(documents), filename)
    try:
        refresh_documents(project, api)
    except APIError as exc:
        project.notices.append(("error", f"Список не обновлён: {exc}"))
    if report.items and all(item.confirmed for item in report.items):
        project.selection_mode = False
        project.selected_documents.clear()
        project.selection_revision += 1
    return report


def start_run(
    project: Project, api: APIClient, message: str, action: str | None = None
) -> str | None:
    """Отправляет запрос и возвращает ID запуска, подтверждённого ответом на POST."""
    if project.active:
        return None
    try:
        run = api.process(project.session_id, message, action)
    except APIError as exc:
        previous_run_id = project.run_id
        project.notices = [("error", f"{exc} {UNKNOWN_RUN}")]
        load_conversation(project, api)
        if project.run is not None and (project.active or project.run_id != previous_run_id):
            project.notices = [("warning", f"{exc} Показан запуск, сохранённый в сессии.")]
        return None
    project.run = run
    project.run_id = run.run_id
    project.notices.clear()
    load_conversation(project, api)
    return run.run_id


def submit_message(
    project: Project, api: APIClient, content: str, files: Sequence[tuple[str, bytes, str]]
) -> str | None:
    """Save a chat message, attach uploads by stable IDs, and enqueue once complete."""
    attachment_rows: list[dict] = []
    prepared: dict[str, tuple[str, bytes, str]] = {}

    def stable_id(key: str) -> str:
        return project.draft_upload_ids.setdefault(key, str(uuid4()))

    for file_index, (filename, data, media_type) in enumerate(files):
        attachment_id = stable_id(f"attachment:{file_index}")
        if filename.lower().endswith(".zip"):
            try:
                archive = unpack_zip(data)
            except ArchiveError as exc:
                items = [
                    {
                        "upload_id": stable_id(f"upload:{file_index}:0"),
                        "filename": filename,
                        "status": "rejected",
                        "detail": str(exc),
                    }
                ]
            else:
                items = []
                entries = archive.entries or [
                    (name, data, kind) for name, data, kind in archive.files
                ]
                for name, member, kind in entries:
                    upload_id = stable_id(f"upload:{file_index}:{len(items)}")
                    if member is None:
                        items.append(
                            {
                                "upload_id": upload_id,
                                "filename": name,
                                "status": "skipped",
                                "detail": "Неподдерживаемый формат",
                            }
                        )
                    else:
                        prepared[upload_id] = (name, member, kind or "application/octet-stream")
                        items.append(
                            {"upload_id": upload_id, "filename": name, "status": "unknown"}
                        )
            attachment_rows.append(
                {
                    "attachment_id": attachment_id,
                    "filename": filename,
                    "kind": "zip",
                    "items": items,
                }
            )
        else:
            upload_id = stable_id(f"upload:{file_index}:0")
            prepared[upload_id] = (filename, data, media_type)
            attachment_rows.append(
                {
                    "attachment_id": attachment_id,
                    "filename": filename,
                    "kind": "file",
                    "items": [{"upload_id": upload_id, "filename": filename, "status": "unknown"}],
                }
            )
    message_id = project.draft_message_id or str(uuid4())
    project.draft_message_id = message_id
    project.last_submitted_message_id = message_id
    project.last_submission_outcome = None
    project.notices.clear()
    try:
        if project.draft_message_saved:
            snapshot = api.snapshot(project.session_id)
            saved_message = next(
                (
                    message
                    for message in (snapshot.messages if snapshot else [])
                    if message.id == message_id
                ),
                None,
            )
            if saved_message is None:
                raise APIError("Сохранённое сообщение не найдено.", 404)
            apply_snapshot(project, snapshot)
        else:
            created_message = api.create_message(
                project.session_id, message_id, content, attachment_rows
            )
            project.record_activity(created_message.created_at)
            saved_message = created_message
            project.draft_message_saved = True
    except APIError as exc:
        try:
            snapshot = api.snapshot(project.session_id)
        except APIError:
            snapshot = None
        saved_message = next(
            (
                message
                for message in (snapshot.messages if snapshot else [])
                if message.id == message_id
            ),
            None,
        )
        if saved_message is None:
            project.pending_messages[message_id] = {
                "content": content,
                "attachments": attachment_rows,
                "files": prepared,
            }
            project.notices = [
                ("warning", f"Ответ на сохранение потерян. Проверьте историю перед повтором. {exc}")
            ]
            return None
        apply_snapshot(project, snapshot)
        project.draft_message_saved = True
    project.pending_messages.pop(message_id, None)
    if saved_message is not None:
        saved_items = {
            item.upload_id: item
            for attachment in saved_message.attachments
            for item in attachment.items
        }
        for row in attachment_rows:
            for item in row["items"]:
                saved_item = saved_items.get(item["upload_id"])
                if saved_item is not None:
                    item["status"] = saved_item.status
                    item["detail"] = saved_item.detail
    project.upload_epoch += 1
    for attachment in attachment_rows:
        for item in attachment["items"]:
            upload_id = item["upload_id"]
            if upload_id not in prepared or item["status"] == "uploaded":
                continue
            name, data, media_type = prepared[upload_id]
            try:
                document = api.upload_message_document(
                    project.session_id, message_id, upload_id, name, data, media_type
                )
                project.record_activity(document.created_at)
                item["status"] = "uploaded"
                project.pending_uploads.pop(upload_id, None)
            except APIError as exc:
                item["status"] = (
                    "unknown" if exc.status is None or exc.status >= 500 else "rejected"
                )
                item["detail"] = str(exc)
                project.pending_uploads[upload_id] = prepared[upload_id]
    if attachment_rows:
        try:
            patch_rows = []
            for attachment in attachment_rows:
                remaining = [item for item in attachment["items"] if item["status"] != "uploaded"]
                if remaining:
                    patch_rows.append({**attachment, "items": remaining})
            if patch_rows:
                api.update_message_attachments(project.session_id, message_id, patch_rows)
        except APIError:
            pass
    load_conversation(project, api)
    saved = next((m for m in project.messages if m.id == message_id), None)
    if attachment_rows and saved is None:
        project.notices = [
            ("warning", "Исход загрузки ещё не подтверждён. Проверьте историю перед продолжением.")
        ]
        return None
    statuses = [item.status for att in (saved.attachments if saved else []) for item in att.items]
    if any(status in {"unknown", "rejected"} for status in statuses):
        project.last_submission_outcome = False
        project.notices = [
            (
                "warning",
                "Не все файлы подтверждены. Проверьте загрузку или добавьте недостающие файлы.",
            )
        ]
        return None
    if attachment_rows and not any(status == "uploaded" for status in statuses):
        project.last_submission_outcome = False
        project.notices = [("warning", "В ZIP нет загруженных документов поддерживаемого формата.")]
        return None
    project.last_submission_outcome = True
    if saved is not None and saved.run_id is not None:
        return saved.run_id
    return _start_saved_message(project, api, message_id) if content.strip() else None


def _start_saved_message(project: Project, api: APIClient, message_id: str) -> str | None:
    """Запускает сохранённую реплику, сверяя неизвестный исход по её ID."""
    try:
        run = api.process(project.session_id, message_id=message_id)
    except APIError as exc:
        load_conversation(project, api)
        saved = next((item for item in project.messages if item.id == message_id), None)
        if saved is not None and saved.run_id is not None:
            return saved.run_id
        project.pending_runs.add(message_id)
        level = "error" if exc.status is not None and exc.status < 500 else "warning"
        project.notices = [(level, f"Запуск не подтверждён. {exc}")]
        return None
    project.pending_runs.discard(message_id)
    project.run = run
    project.run_id = run.run_id
    load_conversation(project, api)
    return run.run_id


def _message_attachments_ready(message: Message) -> bool:
    if not message.attachments:
        return True
    has_upload = False
    for attachment in message.attachments:
        for item in attachment.items:
            if item.status == "uploaded":
                has_upload = True
            elif attachment.kind != "zip" or item.status != "skipped":
                return False
    return has_upload


def can_start_saved_message(message: Message) -> bool:
    return (
        message.role == "user"
        and message.run_id is None
        and bool(message.content.strip())
        and _message_attachments_ready(message)
    )


def check_message_uploads(project: Project, api: APIClient, message_id: str) -> bool:
    """Refresh server-confirmed upload IDs and start the saved text when complete."""
    try:
        snapshot = api.snapshot(project.session_id)
    except APIError as exc:
        project.notices = [("warning", f"Историю пока не удалось сверить. {exc}")]
        return False
    if snapshot is None:
        return False
    apply_snapshot(project, snapshot)
    message = next((item for item in project.messages if item.id == message_id), None)
    if message is None:
        return False
    if not _message_attachments_ready(message):
        project.last_submission_outcome = False
        return False
    if can_start_saved_message(message):
        if project.archived or project.active:
            detail = (
                "Архивный чат доступен только для чтения."
                if project.archived
                else "Дождитесь завершения текущего запуска."
            )
            project.notices = [("warning", detail)]
            return False
        if _start_saved_message(project, api, message_id) is None:
            return False
    project.last_submission_outcome = True
    return True


def retry_pending_message(project: Project, api: APIClient, message_id: str) -> bool:
    """Retry an unconfirmed message creation with its original ID and retained payload."""
    pending = project.pending_messages.get(message_id)
    if pending is None:
        return False
    try:
        snapshot = api.snapshot(project.session_id)
    except APIError:
        project.notices = [
            ("warning", "Историю пока не удалось сверить. Повторите проверку позже.")
        ]
        return False
    if snapshot is None:
        return False
    if any(message.id == message_id for message in snapshot.messages):
        project.pending_messages.pop(message_id, None)
        apply_snapshot(project, snapshot)
        saved = next(message for message in project.messages if message.id == message_id)
        for attachment in saved.attachments:
            failed = []
            for item in attachment.items:
                prepared = pending["files"].get(item.upload_id)
                if item.status == "uploaded" or prepared is None:
                    continue
                name, content, media_type = prepared
                try:
                    document = api.upload_message_document(
                        project.session_id, message_id, item.upload_id, name, content, media_type
                    )
                    project.record_activity(document.created_at)
                    project.pending_uploads.pop(item.upload_id, None)
                except APIError as exc:
                    item.status = (
                        "unknown" if exc.status is None or exc.status >= 500 else "rejected"
                    )
                    item.detail = str(exc)
                    project.pending_uploads[item.upload_id] = prepared
                    failed.append(item.model_dump(mode="json"))
            if failed:
                try:
                    api.update_message_attachments(
                        project.session_id,
                        message_id,
                        [
                            {
                                "attachment_id": attachment.attachment_id,
                                "filename": attachment.filename,
                                "kind": attachment.kind,
                                "items": failed,
                            }
                        ],
                    )
                except APIError:
                    pass
        complete = check_message_uploads(project, api, message_id)
        if project.draft_message_id == message_id:
            project.clear_draft()
        return complete
    try:
        created_message = api.create_message(
            project.session_id, message_id, pending["content"], pending["attachments"]
        )
        project.record_activity(created_message.created_at)
    except APIError as exc:
        project.notices = [("warning", f"Сообщение всё ещё не подтверждено. {exc}")]
        return False
    for attachment in pending["attachments"]:
        for item in attachment["items"]:
            upload = pending["files"].get(item["upload_id"])
            if upload is None:
                continue
            name, content, media_type = upload
            try:
                document = api.upload_message_document(
                    project.session_id, message_id, item["upload_id"], name, content, media_type
                )
                project.record_activity(document.created_at)
                item["status"] = "uploaded"
                project.pending_uploads.pop(item["upload_id"], None)
            except APIError as exc:
                item["status"] = (
                    "unknown" if exc.status is None or exc.status >= 500 else "rejected"
                )
                item["detail"] = str(exc)
                project.pending_uploads[item["upload_id"]] = upload
    try:
        api.update_message_attachments(
            project.session_id,
            message_id,
            [
                {**row, "items": [i for i in row["items"] if i["status"] != "uploaded"]}
                for row in pending["attachments"]
                if any(i["status"] != "uploaded" for i in row["items"])
            ],
        )
    except APIError:
        pass
    project.pending_messages.pop(message_id, None)
    complete = check_message_uploads(project, api, message_id)
    if project.draft_message_id == message_id:
        project.clear_draft()
    return complete


def retry_message_upload(
    project: Project,
    api: APIClient,
    message_id: str,
    upload_id: str,
    filename: str,
    content: bytes,
    content_type: str,
) -> bool:
    """Reconcile first, then retry one missing file with its retained upload ID."""
    project.notices.clear()
    try:
        snapshot = api.snapshot(project.session_id)
    except APIError as exc:
        project.notices = [("warning", f"Историю пока не удалось сверить перед повтором. {exc}")]
        return False
    if snapshot is None:
        return False
    apply_snapshot(project, snapshot)
    message = next((item for item in project.messages if item.id == message_id), None)
    item = next(
        (
            entry
            for attachment in (message.attachments if message else [])
            for entry in attachment.items
            if entry.upload_id == upload_id
        ),
        None,
    )
    if item is None or item.status == "uploaded":
        return check_message_uploads(project, api, message_id)
    parent = next(
        attachment
        for attachment in message.attachments
        if any(entry.upload_id == upload_id for entry in attachment.items)
    )
    try:
        document = api.upload_message_document(
            project.session_id, message_id, upload_id, filename, content, content_type
        )
        project.record_activity(document.created_at)
    except APIError as exc:
        project.notices = [("warning", f"Загрузка не подтверждена. {exc}")]
        item.status = "unknown" if exc.status is None or exc.status >= 500 else "rejected"
        item.detail = str(exc)
        try:
            api.update_message_attachments(
                project.session_id,
                message_id,
                [
                    {
                        "attachment_id": parent.attachment_id,
                        "filename": parent.filename,
                        "kind": parent.kind,
                        "items": [item.model_dump(mode="json")],
                    }
                ],
            )
        except APIError:
            pass
    return check_message_uploads(project, api, message_id)


def replace_rejected_zip(
    project: Project,
    api: APIClient,
    message_id: str,
    attachment_id: str,
    archive_name: str,
    content: bytes,
) -> bool:
    """Replace a persisted corrupt-archive marker after validating a corrected ZIP."""
    project.notices.clear()
    try:
        snapshot = api.snapshot(project.session_id)
    except APIError as exc:
        project.notices = [("warning", f"Историю пока не удалось сверить. {exc}")]
        return False
    if snapshot is None:
        return False
    apply_snapshot(project, snapshot)
    message = next((entry for entry in project.messages if entry.id == message_id), None)
    attachment = next(
        (
            entry
            for entry in (message.attachments if message else [])
            if entry.attachment_id == attachment_id
        ),
        None,
    )
    if attachment is None:
        return False
    marker = next(
        (
            entry
            for entry in attachment.items
            if entry.filename == attachment.filename and entry.status == "rejected"
        ),
        None,
    )
    if marker is None:
        return False
    try:
        archive = unpack_zip(content)
    except ArchiveError as exc:
        marker.detail = f"{marker.detail or 'Повреждённый архив.'} Повтор: {exc}"
        try:
            api.update_message_attachments(
                project.session_id,
                message_id,
                [
                    {
                        "attachment_id": attachment_id,
                        "filename": attachment.filename,
                        "kind": "zip",
                        "items": [marker.model_dump(mode="json")],
                    }
                ],
            )
        except APIError:
            pass
        return False
    items = [
        {
            "upload_id": marker.upload_id,
            "filename": marker.filename,
            "status": "skipped",
            "detail": (f"{marker.detail or 'Повреждённый архив.'} Архив заменён пользователем."),
        }
    ]
    prepared = {}
    entries = archive.entries or [(name, data, media) for name, data, media in archive.files]
    for name, data, media_type in entries:
        upload_id = str(uuid4())
        if data is None:
            items.append(
                {
                    "upload_id": upload_id,
                    "filename": name,
                    "status": "skipped",
                    "detail": "Неподдерживаемый формат",
                }
            )
        else:
            items.append({"upload_id": upload_id, "filename": name, "status": "unknown"})
            prepared[upload_id] = (name, data, media_type or "application/octet-stream")
    row = {
        "attachment_id": attachment_id,
        "filename": attachment.filename,
        "kind": "zip",
        "items": items,
    }
    try:
        api.update_message_attachments(project.session_id, message_id, [row])
    except APIError as exc:
        project.notices = [("error", f"Замена архива не сохранена. {exc}")]
        return False
    for item in items[1:]:
        upload = prepared.get(item["upload_id"])
        if upload is None:
            continue
        name, data, media_type = upload
        try:
            document = api.upload_message_document(
                project.session_id, message_id, item["upload_id"], name, data, media_type
            )
            project.record_activity(document.created_at)
            item["status"] = "uploaded"
        except APIError as exc:
            item["status"] = "unknown" if exc.status is None or exc.status >= 500 else "rejected"
            item["detail"] = str(exc)
    failed = [item for item in items[1:] if item["status"] in {"unknown", "rejected"}]
    if failed:
        try:
            api.update_message_attachments(
                project.session_id,
                message_id,
                [{**row, "items": failed}],
            )
        except APIError:
            pass
    return check_message_uploads(project, api, message_id)


def add_files_to_message(
    project: Project,
    api: APIClient,
    message_id: str,
    files: Sequence[tuple[str, bytes, str]],
) -> bool:
    """Append newly selected supported files to an existing saved user message."""
    project.notices.clear()
    try:
        snapshot = api.snapshot(project.session_id)
    except APIError as exc:
        project.notices = [("warning", f"Историю пока не удалось сверить. {exc}")]
        return False
    if snapshot is None:
        return False
    apply_snapshot(project, snapshot)
    message = next((entry for entry in project.messages if entry.id == message_id), None)
    if message is None:
        return False
    rows = []
    prepared = {}
    for filename, content, media_type in files:
        if filename.lower().endswith(".zip"):
            try:
                archive = unpack_zip(content)
            except ArchiveError as exc:
                rows.append(
                    {
                        "attachment_id": str(uuid4()),
                        "filename": filename,
                        "kind": "zip",
                        "items": [
                            {
                                "upload_id": str(uuid4()),
                                "filename": filename,
                                "status": "rejected",
                                "detail": str(exc),
                            }
                        ],
                    }
                )
                continue
            items = []
            entries = archive.entries or [
                (name, data, media) for name, data, media in archive.files
            ]
            for name, data, kind in entries:
                upload_id = str(uuid4())
                if data is None:
                    items.append(
                        {
                            "upload_id": upload_id,
                            "filename": name,
                            "status": "skipped",
                            "detail": "Неподдерживаемый формат",
                        }
                    )
                else:
                    items.append({"upload_id": upload_id, "filename": name, "status": "unknown"})
                    prepared[upload_id] = (name, data, kind or "application/octet-stream")
            rows.append(
                {"attachment_id": str(uuid4()), "filename": filename, "kind": "zip", "items": items}
            )
        else:
            upload_id = str(uuid4())
            prepared[upload_id] = (filename, content, media_type)
            rows.append(
                {
                    "attachment_id": str(uuid4()),
                    "filename": filename,
                    "kind": "file",
                    "items": [{"upload_id": upload_id, "filename": filename, "status": "unknown"}],
                }
            )
    try:
        api.update_message_attachments(project.session_id, message_id, rows)
    except APIError as exc:
        project.notices = [("error", f"Добавление файлов не сохранено. {exc}")]
        return False
    for row in rows:
        for item in row["items"]:
            upload = prepared.get(item["upload_id"])
            if upload is None:
                continue
            name, data, kind = upload
            try:
                document = api.upload_message_document(
                    project.session_id, message_id, item["upload_id"], name, data, kind
                )
                project.record_activity(document.created_at)
            except APIError as exc:
                item["status"] = (
                    "unknown" if exc.status is None or exc.status >= 500 else "rejected"
                )
                item["detail"] = str(exc)
    failed = [
        {**row, "items": [item for item in row["items"] if item["status"] != "uploaded"]}
        for row in rows
        if any(item["status"] != "uploaded" for item in row["items"])
    ]
    if failed:
        try:
            api.update_message_attachments(project.session_id, message_id, failed)
        except APIError:
            pass
    return check_message_uploads(project, api, message_id)


def answer_question(project: Project, api: APIClient, answer: str) -> None:
    """Ответ на вопрос графа: текст кнопки или свой текст пользователя."""
    run = project.run
    if run is None or run.status != RunStatus.WAITING_FOR_INPUT or run.question is None:
        return
    try:
        project.run = api.reply(project.session_id, run.run_id, run.question.question_id, answer)
    except APIError as exc:
        project.notices = [("error", f"Ответ не отправлен: {exc}")]
    else:
        project.notices.clear()
        project.draft_text = ""
        project.upload_epoch += 1
        load_conversation(project, api)


def cancel_run(project: Project, api: APIClient) -> None:
    if not project.active or project.run_id is None:
        return
    try:
        project.run = api.cancel(project.session_id, project.run_id)
    except APIError as exc:
        project.notices = [("error", f"Запуск не отменён: {exc}")]
    else:
        # The cancel endpoint acknowledges the request; a running worker may
        # still own the slot until a later status poll becomes terminal.
        if not project.active:
            load_conversation(project, api)


def refresh_run(project: Project, api: APIClient) -> None:
    if project.run_id:
        project.run = api.status(project.session_id, project.run_id)


def load_conversation(project: Project, api: APIClient) -> None:
    """Диалог, результаты запусков и текущий запуск с сервера. При ошибке чтения остаётся
    последнее известное состояние."""
    try:
        snapshot = api.snapshot(project.session_id)
    except APIError as exc:
        project.notices.append(("error", f"Диалог не обновлён: {exc}"))
        return
    if snapshot is not None:
        apply_snapshot(project, snapshot)


def _conversation_state(project: Project) -> tuple:
    return (
        project.name,
        project.description,
        project.archived,
        project.pinned,
        project.sidebar_order,
        project.messages,
        project.documents_loaded,
        project.documents,
        project.run,
        project.run_id,
        len(project.pending_runs),
    )


def apply_snapshot(project: Project, snapshot: Snapshot) -> bool:
    """Apply the server state in place and report whether it changed the view."""
    previous = _conversation_state(project)
    project.apply_metadata(snapshot)
    project.messages = snapshot.messages
    project.pending_runs.difference_update(m.id for m in snapshot.messages if m.run_id)
    if not project.documents_loaded or project.documents != snapshot.documents:
        _set_documents(project, snapshot.documents)
    project.run = snapshot.active_run or snapshot.last_run
    project.run_id = project.run.run_id if project.run else None
    return previous != _conversation_state(project)
