"""Workspace operations keep last confirmed state on failed reads."""

from collections.abc import Iterable

if __package__:
    from .api_client import APIClient, APIError
    from .models import Project
else:
    from api_client import APIClient, APIError
    from models import Project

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
    project.downloads = {
        key: value for key, value in project.downloads.items() if key in visible_ids
    }


def upload_files(
    project: Project, api: APIClient, files: Iterable[tuple[str, bytes, str]], doc_type: str = ""
) -> None:
    project.notices.clear()
    for filename, content, content_type in files:
        try:
            doc = api.upload(project.session_id, filename, content, content_type, doc_type)
            project.notices.append(("success", f"Загружен {doc.filename}"))
        except APIError as exc:
            project.notices.append(("error", f"{filename}: {exc} {UNKNOWN_UPLOAD}"))
    project.upload_epoch += 1
    try:
        refresh_documents(project, api)
    except APIError as exc:
        project.notices.append(("error", f"Список не обновлён: {exc}"))


def delete_document(project: Project, api: APIClient, doc_id: str, filename: str) -> None:
    # Retain identity even when the server has already hidden the document.
    project.pending_deletes[doc_id] = filename
    try:
        api.delete(project.session_id, doc_id)
    except APIError as exc:
        project.notices = [
            (
                "error",
                f"{exc} Удаление не подтверждено. "
                "Документ может быть скрыт, а очистка ещё не завершена. "
                "Известный ID сохранён для ручного повтора.",
            )
        ]
    else:
        del project.pending_deletes[doc_id]
        project.downloads.pop(doc_id, None)
        project.notices = [("success", "Удаление подтверждено API.")]
    try:
        refresh_documents(project, api)
    except APIError as exc:
        project.notices.append(("error", f"Список не обновлён: {exc}"))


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
