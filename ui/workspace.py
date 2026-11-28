"""Workspace operations keep last confirmed state on failed reads."""

from collections.abc import Callable, Iterable, Sequence

if __package__:
    from .api_client import APIClient, APIError
    from .archives import ArchiveError, short_filename, unpack_zip, unsupported_warning
    from .models import DeleteOutcome, DeleteReport, Project, UploadOutcome, UploadReport
else:
    from api_client import APIClient, APIError
    from archives import ArchiveError, short_filename, unpack_zip, unsupported_warning
    from models import DeleteOutcome, DeleteReport, Project, UploadOutcome, UploadReport

UNKNOWN_UPLOAD = (
    "Исход загрузки не подтверждён: файл мог сохраниться. Обновите список перед "
    "ручным повтором; отсутствие файла не доказывает откат операции."
)
UNKNOWN_RUN = (
    "ID нового запуска неизвестен. Он мог попасть в очередь. Автоматического повтора нет. "
    "По session_id найти активный run пока нельзя; откройте запуск по известному run_id."
)


def refresh_documents(project: Project, api: APIClient) -> None:
    project.documents = api.documents(project.session_id)
    project.documents_loaded = True
    visible_ids = {doc.id for doc in project.documents}
    project.selected_documents.intersection_update(visible_ids)
    project.selection_revision += 1
    project.downloads = {
        key: value for key, value in project.downloads.items() if key in visible_ids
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


def start_run(project: Project, api: APIClient) -> None:
    if project.active:
        return
    try:
        run = api.process(project.session_id)
    except APIError as exc:
        project.run_uncertain = True
        project.notices = [("error", f"{exc} {UNKNOWN_RUN}")]
    else:
        project.run = run
        project.run_id = run.run_id
        project.run_uncertain = False
        project.notices.clear()


def refresh_run(project: Project, api: APIClient) -> None:
    if project.run_id:
        project.run = api.status(project.session_id, project.run_id)
