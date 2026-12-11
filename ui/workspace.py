"""Workspace operations keep last confirmed state on failed reads."""

from collections.abc import Callable, Iterable, Sequence

if __package__:
    from .api_client import APIClient, APIError
    from .archives import ArchiveError, short_filename, unpack_zip, unsupported_warning
    from .models import (
        DeleteOutcome,
        DeleteReport,
        Document,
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
    for doc in documents:
        project.record_activity(doc.created_at)
    # в панели — загруженные пользователем; протоколы и исправленные документы — в диалоге
    project.documents = [doc for doc in documents if doc.kind == "input"]
    project.documents_loaded = True
    visible_ids = {doc.id for doc in project.documents}
    project.selected_documents.intersection_update(visible_ids)
    project.selection_revision += 1
    kept = visible_ids | {doc.id for doc in project.outputs}
    project.downloads = {key: value for key, value in project.downloads.items() if key in kept}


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


def delete_document(project: Project, api: APIClient, doc_id: str, filename: str) -> None:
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
        project.notices = [("success", "Удаление подтверждено API.")]
    try:
        refresh_documents(project, api)
    except APIError as exc:
        project.notices.append(("error", f"Список не обновлён: {exc}"))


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
        load_conversation(project, api)


def cancel_run(project: Project, api: APIClient) -> None:
    if not project.active or project.run_id is None:
        return
    try:
        project.run = api.cancel(project.session_id, project.run_id)
    except APIError as exc:
        project.notices = [("error", f"Запуск не отменён: {exc}")]
    else:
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


def apply_snapshot(project: Project, snapshot: Snapshot) -> None:
    project.apply_metadata(snapshot)
    project.messages = snapshot.messages
    project.outputs = [doc for doc in snapshot.documents if doc.kind != "input"]
    _set_documents(project, snapshot.documents)
    project.run = snapshot.active_run or snapshot.last_run
    project.run_id = project.run.run_id if project.run else None
