"""Streamlit workspace for the HTTP capabilities available before issues 56–58."""

from pathlib import Path
from uuid import uuid4

import streamlit as st

if __package__:
    from .api_client import APIClient, APIError
    from .browser_storage import InvalidWorkspaceIndex, encode_index, exchange, restore_index
    from .models import Project, RunStatus, UserSubmission
    from .workspace import (
        delete_document,
        refresh_documents,
        refresh_run,
        start_run,
        upload_files,
    )
else:
    from api_client import APIClient, APIError
    from browser_storage import InvalidWorkspaceIndex, encode_index, exchange, restore_index
    from models import Project, RunStatus, UserSubmission
    from workspace import (
        delete_document,
        refresh_documents,
        refresh_run,
        start_run,
        upload_files,
    )

st.set_page_config(
    page_title="edu-doc-agent", page_icon="📚", layout="wide", initial_sidebar_state="expanded"
)
api = APIClient()

STATUS_LABELS = {
    RunStatus.QUEUED: "В очереди",
    RunStatus.RUNNING: "Выполняется",
    RunStatus.WAITING_FOR_INPUT: "Ожидает ввода",
    RunStatus.COMPLETED: "Обработчик завершён",
    RunStatus.FAILED: "Ошибка обработчика",
    RunStatus.CANCELLED: "Отменён",
}


def select(project: Project) -> None:
    st.session_state.selected_session = project.session_id
    sync_url(project)


def sync_url(project: Project) -> None:
    st.query_params["session_id"] = project.session_id
    if project.run_id:
        st.query_params["run_id"] = project.run_id
    elif "run_id" in st.query_params:
        del st.query_params["run_id"]


if "projects" not in st.session_state:
    result = exchange(api.base_url, None)
    if result.get("loaded") is None:
        st.caption("Восстанавливаем рабочие области из этого браузера…")
        st.stop()
    loaded = result["loaded"]
    st.session_state.workspace_storage_error = bool(loaded["error"])
    try:
        projects, selected = restore_index(
            loaded["raw"], st.query_params.get("session_id"), st.query_params.get("run_id")
        )
    except InvalidWorkspaceIndex:
        # Keep the original browser data intact for recovery.
        st.session_state.workspace_storage_error = True
        projects, selected = restore_index(
            None, st.query_params.get("session_id"), st.query_params.get("run_id")
        )
    st.session_state.projects = projects
    st.session_state.selected_session = selected
    if selected is not None:
        sync_url(projects[selected])
    st.rerun()

storage_error = st.session_state.get("workspace_storage_error", False)
if not storage_error:
    result = exchange(
        api.base_url,
        encode_index(st.session_state.projects, st.session_state.selected_session),
    )
    storage_error = bool(result.get("storage_error"))
if storage_error:
    st.warning(
        "Не удалось восстановить или сохранить локальный список в браузере. "
        "Изменения рабочих областей могут потеряться после обновления. "
        "Документы в backend не затронуты; сохраните URL нужной области."
    )

projects = st.session_state.projects
project = projects.get(st.session_state.selected_session)
if project is not None:
    sync_url(project)
st.session_state.setdefault("attachments_open", False)

st.html("<style>" + Path(__file__).with_name("layout.css").read_text(encoding="utf-8") + "</style>")
if st.session_state.attachments_open:
    st.html("""<style>
    @media (min-width: 901px) {
        [data-testid="stMainBlockContainer"], [data-testid="stBottomBlockContainer"] {
            padding-right: calc(340px + 2rem);
        }
    }
    </style>""")

if project is not None and not project.documents_loaded:
    try:
        refresh_documents(project, api)
    except APIError as exc:
        st.sidebar.error(f"Не удалось получить документы проекта: {exc}")


@st.fragment(
    run_every="3s"
    if project and project.run_id and (project.active or project.run is None)
    else None
)
def render_status() -> None:
    was_polling = project.active or project.run is None
    was_active = project.active
    with st.expander("Сведения о запуске"):
        if project.run_id:
            st.text(f"run_id: {project.run_id}")
            manual = st.button("Обновить статус", key=f"status_{project.session_id}")
            if was_polling or manual:
                try:
                    refresh_run(project, api)
                except APIError as exc:
                    st.error(f"Статус не обновлён; последнее известное состояние сохранено. {exc}")
                else:
                    if was_active != project.active or (was_polling and not project.active):
                        st.rerun()
            if project.run and project.run.updated_at:
                st.caption(f"Обновлён сервером: {project.run.updated_at.isoformat()}")
        else:
            st.caption("Запусков пока нет.")
    label = STATUS_LABELS[project.run.status] if project.run else "Готов к работе"
    st.caption(f"Статус: {label}")
    if project.run and project.run.status == RunStatus.WAITING_FOR_INPUT:
        st.warning("Ответ на уточнение и отмена пока недоступны.")
    if project.run_uncertain:
        st.warning(
            "Исход последнего запуска не подтверждён, ID нового запуска неизвестен. "
            "Автоматического повтора нет. Известный run_id можно открыть в технических деталях."
        )


def render_documents() -> None:
    heading, refresh, close = st.columns([6, 1, 1], vertical_alignment="center", gap="small")
    heading.markdown("#### Прикреплённые документы")
    close.button(
        "Закрыть прикреплённые документы",
        icon=":material/close:",
        type="tertiary",
        on_click=toggle_attachments,
        key="close_attachments",
    )
    if refresh.button(
        "Обновить список",
        icon=":material/refresh:",
        type="tertiary",
        key=f"refresh_{project.session_id}",
    ):
        try:
            refresh_documents(project, api)
        except APIError as exc:
            st.error(str(exc))
    st.caption("Прикрепляйте документы через ＋ в поле ввода.")
    for document in project.documents:
        # Prepare bytes on opening the panel, so the icon downloads in a single click.
        # Keep successful reads across reruns; file contents are immutable for a document ID.
        download_error = None
        if document.id not in project.downloads:
            try:
                project.downloads[document.id] = api.download(project.session_id, document.id)
            except APIError as exc:
                download_error = str(exc)
        with st.container(key=f"attachment_row_{document.id}"):
            name, download, delete = st.columns([6, 1, 1], vertical_alignment="center", gap="small")
            with name:
                st.text(document.filename)
                st.caption(f"{document.size_bytes / 1024:.1f} КиБ")
            with download:
                st.download_button(
                    "Скачать",
                    project.downloads.get(document.id, b""),
                    file_name=document.filename,
                    mime=document.content_type,
                    key=f"download_{project.session_id}_{document.id}",
                    icon=":material/download:",
                    type="tertiary",
                    help=f"Скачать {document.filename}",
                    on_click="ignore",
                    disabled=download_error is not None,
                )
            if delete.button(
                "Удалить",
                icon=":material/delete:",
                type="tertiary",
                help=f"Удалить {document.filename}",
                key=f"delete_{project.session_id}_{document.id}",
                disabled=project.active,
            ):
                delete_document(project, api, document.id, document.filename)
                st.rerun()
            if download_error:
                st.caption(f"Скачивание недоступно: {download_error}")
    for doc_id, filename in list(project.pending_deletes.items()):
        st.warning(f"Неподтверждённое удаление: {filename}")
        if st.button("Повторить удаление", key=f"retry_{project.session_id}_{doc_id}"):
            delete_document(project, api, doc_id, filename)
            st.rerun()


def close_project_editor() -> None:
    st.session_state.pop("editing_project", None)


@st.dialog("Редактировать проект", on_dismiss=close_project_editor)
def edit_project(session_id: str) -> None:
    edited_project = projects[session_id]
    with st.form(f"edit_project_{session_id}"):
        edited_name = st.text_input("Название проекта", value=edited_project.name)
        edited_description = st.text_area(
            "Описание проекта", value=edited_project.description, height=80
        )
        st.caption("Название и описание сохраняются только в этом браузере.")
        saved = st.form_submit_button("Сохранить")
    if saved:
        if edited_name.strip():
            edited_project.name = edited_name.strip()
            edited_project.description = edited_description.strip()
            close_project_editor()
            st.rerun()
        else:
            st.warning("Введите название проекта.")


with st.sidebar:
    st.title("Проекты")
    for item in list(projects.values()):
        active_prefix = "active_" if item.session_id == st.session_state.selected_session else ""
        with st.container(key=f"project_row_{active_prefix}{item.session_id}"):
            name_column, edit_column = st.columns([7, 1], vertical_alignment="center", gap="small")
            if name_column.button(
                item.name,
                key=f"select_{item.session_id}",
                type="tertiary",
                width="stretch",
            ):
                select(item)
                st.rerun()
            if edit_column.button(
                "Редактировать проект",
                icon=":material/edit:",
                type="tertiary",
                key=f"edit_{item.session_id}",
            ):
                st.session_state.editing_project = item.session_id
    with st.expander("＋ Новый проект"):
        with st.form("create-project", clear_on_submit=True):
            name = st.text_input("Название ОП", placeholder="Например, Математика — 2026")
            description = st.text_area("Описание", height=80)
            submitted = st.form_submit_button("Создать", type="primary", use_container_width=True)
        if submitted:
            if name.strip():
                session_id = str(uuid4())
                projects[session_id] = Project(session_id, name.strip(), description.strip())
                select(projects[session_id])
                st.rerun()
            else:
                st.warning("Введите название проекта.")
    st.caption("Проекты сохраняются в этом браузере · временно до #58")
    if project is None:
        st.caption("Создайте первый проект, чтобы начать работу.")
    else:
        if project.description:
            st.caption(project.description)
        st.divider()
        render_status()
        with st.expander("Технические детали"):
            st.text(f"session_id: {project.session_id}")
            st.caption(
                "Обработчик пока выполняет заглушку: содержимое документов не проверяется. "
                "completed означает завершение обработчика, а не отсутствие нарушений. "
                "Ответы модели и протоколы появятся после #56 и подключения графа."
            )
            if st.button("Запустить обработчик", disabled=project.active):
                start_run(project, api)
                sync_url(project)
                st.rerun()
            with st.form(f"open_run_{project.session_id}"):
                run_id = st.text_input("Известный run_id")
                if st.form_submit_button("Открыть запуск") and run_id.strip():
                    try:
                        run = api.status(project.session_id, run_id.strip())
                    except APIError as exc:
                        st.error(str(exc))
                    else:
                        project.run_id, project.run = run.run_id, run
                        project.run_uncertain = False
                        project.notices.clear()
                        sync_url(project)
                        st.rerun()
            with st.form(f"open_session_{project.session_id}"):
                known_id = st.text_input("Известный session_id")
                if st.form_submit_button("Открыть сессию") and known_id.strip():
                    session_id = known_id.strip()
                    if session_id not in projects:
                        projects[session_id] = Project(session_id, f"Проект {session_id[:8]}")
                    select(projects[session_id])
                    st.rerun()
            with st.form(f"delete_known_{project.session_id}"):
                doc_id = st.text_input("Известный doc_id для повторной очистки")
                if st.form_submit_button("Повторить по ID") and doc_id.strip():
                    delete_document(project, api, doc_id.strip(), doc_id.strip())
                    st.rerun()
            if st.button("Проверить HTTP API"):
                try:
                    api.health()
                    st.success("HTTP API отвечает.")
                except APIError as exc:
                    st.error(str(exc))
            st.caption("/health не проверяет готовность БД, Redis, worker или LLM.")
            st.caption("DOCX, XLSX, PDF. Лимит размера файла определяет backend.")

editing_project = st.session_state.get("editing_project")
if editing_project in projects:
    edit_project(editing_project)

if project is None:
    with st.container(key="conversation"):
        st.subheader("Создайте первый проект")
        st.caption(
            "Укажите название в левой панели — документы и диалог будут связаны с этим проектом."
        )
    st.chat_input("Сообщение", disabled=True)
    st.stop()


def toggle_attachments() -> None:
    st.session_state.attachments_open = not st.session_state.attachments_open


if not st.session_state.attachments_open:
    with st.container(key="attachments_menu"):
        with st.popover("Ещё", icon=":material/more_horiz:", type="tertiary"):
            with st.container(key="more_menu_items", width="content"):
                st.button(
                    "Прикреплённые документы",
                    type="tertiary",
                    width="content",
                    on_click=toggle_attachments,
                    key="open_attachments",
                )
if st.session_state.attachments_open:
    with st.container(key="attachments_panel"):
        render_documents()

with st.container(key="conversation"):
    st.caption(project.name)
    for entry in project.submissions:
        with st.chat_message("user"):
            if entry.text:
                st.markdown(entry.text)
                st.caption("Текст не отправлен модели.")
            for filename in entry.filenames:
                st.text(f"📎 {filename}")
            if entry.filenames:
                st.caption("Исход загрузки каждого файла показан ниже.")
        if entry.notices:
            st.caption("Уведомление интерфейса")
            for level, message in entry.notices:
                getattr(st, level)(message)
    if project.notices:
        st.caption("Уведомление интерфейса")
        for level, message in project.notices:
            getattr(st, level)(message)

# At the root of the app, chat_input is natively pinned to the viewport bottom.
submission = st.chat_input(
    "Сообщение",
    key=f"attachments_{project.session_id}_{project.upload_epoch}",
    accept_file="multiple",
    file_type=["pdf", "docx", "xlsx"],
    max_upload_size=2_147_483_647,
)
if submission:
    filenames = tuple(file.name for file in submission.files)
    if submission.files:
        upload_files(
            project,
            api,
            (
                (file.name, file.getvalue(), file.type or "application/octet-stream")
                for file in submission.files
            ),
        )
    else:
        project.notices.clear()
        project.upload_epoch += 1
    if submission.text.strip():
        project.notices.append(("warning", "Текст не отправлен: диалог с моделью пока недоступен."))
    project.submissions.append(
        UserSubmission(
            text=submission.text.strip(),
            filenames=filenames,
            notices=tuple(project.notices),
        )
    )
    project.notices.clear()
    st.rerun()
