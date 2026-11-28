"""Streamlit workspace for the HTTP capabilities available before issues 56–58."""

from html import escape
from pathlib import Path
from uuid import uuid4

import streamlit as st

if __package__:
    from .api_client import APIClient, APIError
    from .archives import pack_documents, selected_download, short_filename
    from .browser_storage import InvalidWorkspaceIndex, encode_index, exchange, restore_index
    from .models import Project, RunStatus, UploadReport, UserSubmission
    from .workspace import (
        UNKNOWN_UPLOAD,
        delete_document,
        delete_documents,
        refresh_documents,
        refresh_run,
        start_run,
        upload_files,
    )
else:
    from api_client import APIClient, APIError
    from archives import pack_documents, selected_download, short_filename
    from browser_storage import InvalidWorkspaceIndex, encode_index, exchange, restore_index
    from models import Project, RunStatus, UploadReport, UserSubmission
    from workspace import (
        UNKNOWN_UPLOAD,
        delete_document,
        delete_documents,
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


def toggle_document_selection() -> None:
    if project.selection_mode:
        cancel_document_selection()
    else:
        project.selection_mode = True


def select_all_documents() -> None:
    project.selected_documents = {doc.id for doc in project.documents}
    project.selection_revision += 1


def cancel_document_selection() -> None:
    project.selected_documents.clear()
    project.selection_mode = False
    project.selection_revision += 1


def invert_document_selection() -> None:
    visible = {doc.id for doc in project.documents}
    project.selected_documents = visible - project.selected_documents
    project.selection_revision += 1


def update_document_selection(session_id: str, doc_id: str, key: str) -> None:
    target = projects[session_id]
    if st.session_state[key] and any(doc.id == doc_id for doc in target.documents):
        target.selected_documents.add(doc_id)
    else:
        target.selected_documents.discard(doc_id)


def render_documents() -> None:
    heading, download_all, select, refresh, close = st.columns(
        [6, 1, 1, 1, 1], vertical_alignment="center", gap="small"
    )
    heading.markdown("#### Прикреплённые документы")
    all_download_placeholder = download_all.empty()
    select.button(
        "Выбрать",
        icon=":material/checklist:",
        type="tertiary",
        key=f"enable_selection_{project.session_id}",
        on_click=toggle_document_selection,
        disabled=not project.documents,
    )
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
    if project.selection_mode:
        with st.container(key="selection_toolbar"):
            counter, all_items, invert, clear, download_selected, trash = st.columns(
                [6, 1, 1, 1, 1, 1], vertical_alignment="center", gap="small"
            )
            counter.caption(f"Выбрано: {len(project.selected_documents)}")
            all_items.button(
                "Выбрать все",
                icon=":material/select_all:",
                type="tertiary",
                help="Выбрать все",
                on_click=select_all_documents,
                disabled=not project.documents,
            )
            invert.button(
                "Инвертировать выбор",
                icon=":material/swap_horiz:",
                type="tertiary",
                help="Инвертировать выбор",
                on_click=invert_document_selection,
                disabled=not project.documents,
            )
            clear.button(
                "Отменить выбор",
                icon=":material/close:",
                type="tertiary",
                help="Отменить выбор",
                on_click=cancel_document_selection,
            )
            selected_download_placeholder = download_selected.empty()
            if trash.button(
                "Удалить выбранные",
                icon=":material/delete:",
                type="tertiary",
                help="Удалить выбранные",
                disabled=project.active or not project.selected_documents,
                key="delete_selected",
            ):
                chosen = [
                    (doc.id, doc.filename)
                    for doc in project.documents
                    if doc.id in project.selected_documents
                ]
                st.session_state.deleting_documents = (project.session_id, chosen)
                st.rerun()
        if project.active:
            st.caption("Дождитесь завершения запуска")
    if project.last_deletion is not None:
        st.caption(project.last_deletion.summary)
        with st.expander("Результаты удаления"):
            for result in project.last_deletion.items:
                st.text(
                    f"{result.filename} — {'Удалено' if result.confirmed else 'Не подтверждено'}"
                )
                if result.detail:
                    st.caption(result.detail)
        if any(not result.confirmed for result in project.last_deletion.items):
            st.caption(
                "Неподтверждённые удаления можно повторить вручную ниже. "
                "Отсутствие документа в списке не подтверждает завершение очистки."
            )
    for document in project.documents:
        # Prepare bytes on opening the panel, so the icon downloads in a single click.
        # Keep successful reads across reruns; file contents are immutable for a document ID.
        download_error = None
        if document.id not in project.downloads:
            try:
                project.downloads[document.id] = api.download(project.session_id, document.id)
            except APIError as exc:
                download_error = str(exc)
        prefix = "selected_" if project.selection_mode else ""
        with st.container(key=f"attachment_row_{prefix}{document.id}"):
            if project.selection_mode:
                check, name, download, delete = st.columns(
                    [1, 6, 1, 1], vertical_alignment="center", gap="small"
                )
                key = f"selected_{project.session_id}_{project.selection_revision}_{document.id}"
                check.checkbox(
                    f"Выбрать {document.filename}",
                    label_visibility="collapsed",
                    value=document.id in project.selected_documents,
                    key=key,
                    on_change=update_document_selection,
                    args=(project.session_id, document.id, key),
                )
            else:
                name, download, delete = st.columns(
                    [6, 1, 1], vertical_alignment="center", gap="small"
                )
            with name:
                filename = document.filename
                middle = len(filename) // 2
                st.markdown(
                    '<div class="attachment-filename">'
                    f"<span><bdi>{escape(filename[:middle])}</bdi></span>"
                    f'<span dir="rtl"><bdi>{escape(filename[middle:])}</bdi></span>'
                    "</div>",
                    unsafe_allow_html=True,
                    help=filename,
                )
                if document.size_bytes < 1024 * 1024:
                    st.caption(f"{document.size_bytes / 1024:.1f} КиБ")
                else:
                    st.caption(f"{document.size_bytes / (1024 * 1024):.1f} МиБ")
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
                st.session_state.deleting_document = (
                    project.session_id,
                    document.id,
                    document.filename,
                )
                st.rerun()
            if project.active:
                st.caption("Дождитесь завершения запуска")
            if download_error:
                st.caption(f"Скачивание недоступно: {download_error}")
    selected = [doc for doc in project.documents if doc.id in project.selected_documents]
    all_ready = bool(project.documents) and all(
        doc.id in project.downloads for doc in project.documents
    )
    selected_ready = bool(selected) and all(doc.id in project.downloads for doc in selected)
    all_download_placeholder.download_button(
        "Скачать все",
        pack_documents([(doc.filename, project.downloads[doc.id]) for doc in project.documents])
        if all_ready
        else b"",
        file_name="documents.zip",
        mime="application/zip",
        icon=":material/download:",
        type="tertiary",
        help="Скачать все",
        disabled=not all_ready,
        on_click="ignore",
    )
    if project.selection_mode:
        content, filename, mime = (
            selected_download(
                [(doc.filename, project.downloads[doc.id], doc.content_type) for doc in selected]
            )
            if selected_ready
            else (b"", "selected-documents.zip", "application/zip")
        )
        selected_download_placeholder.download_button(
            "Скачать выбранные",
            content,
            file_name=filename,
            mime=mime,
            icon=":material/download:",
            type="tertiary",
            help="Скачать выбранные",
            disabled=not selected_ready,
            on_click="ignore",
        )
    if project.documents and not all_ready:
        st.caption("ZIP доступен, когда прочитаны все документы, которые в него входят.")
    for doc_id, filename in list(project.pending_deletes.items()):
        st.warning(f"Неподтверждённое удаление: {filename}")
        if st.button("Повторить удаление", key=f"retry_{project.session_id}_{doc_id}"):
            delete_document(project, api, doc_id, filename)
            st.rerun()


def close_project_editor() -> None:
    st.session_state.pop("editing_project", None)


def close_delete_confirmation() -> None:
    st.session_state.pop("deleting_document", None)


def close_bulk_confirmation() -> None:
    st.session_state.pop("deleting_documents", None)


@st.dialog("Удалить выбранные документы?", on_dismiss=close_bulk_confirmation)
def confirm_bulk_delete(session_id: str, chosen: list[tuple[str, str]]) -> None:
    target = projects[session_id]
    st.write(f"Будут удалены документы проекта «{target.name}»: {len(chosen)}")
    with st.expander("Список удаляемых документов", expanded=False):
        for _, filename in chosen:
            st.text(filename)
    st.caption(
        "Удаляются документы проекта вместе с файлами. "
        "Для неподтверждённых результатов сохранится ручной повтор."
    )
    if target.active:
        st.caption("Дождитесь завершения запуска")
    with st.container(horizontal=True, horizontal_alignment="distribute", wrap=False):
        if st.button("Отмена"):
            close_bulk_confirmation()
            st.rerun()
        confirmed = st.button("Удалить", key="confirm_bulk_delete", disabled=target.active)
    if confirmed:
        bar = st.progress(0, text=f"Обработано: 0/{len(chosen)}")

        def update_progress(done: int, total: int, filename: str) -> None:
            bar.progress(
                done / total, text=f"Обработано: {done}/{total} — {short_filename(filename)}"
            )

        delete_documents(target, api, chosen, progress=update_progress)
        close_bulk_confirmation()
        st.rerun()


@st.dialog("Удалить документ?", on_dismiss=close_delete_confirmation)
def confirm_delete(session_id: str, doc_id: str, filename: str) -> None:
    target = projects[session_id]
    st.write("Будет удалён документ проекта:")
    st.text(f"Проект: {target.name}")
    st.text(filename)
    st.caption(
        "Удаляется документ этого проекта вместе с файлом. "
        "При ошибке или потере ответа исход может быть неизвестен."
    )
    if target.active:
        st.caption("Дождитесь завершения запуска")
    with st.container(horizontal=True, horizontal_alignment="distribute", wrap=False):
        if st.button("Отмена"):
            close_delete_confirmation()
            st.rerun()
        confirmed = st.button("Удалить", key="confirm_single_delete", disabled=target.active)
    if confirmed:
        delete_document(target, api, doc_id, filename)
        close_delete_confirmation()
        st.rerun()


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
            st.caption(
                "DOCX, XLSX, PDF и ZIP с этими документами. Лимит каждого документа задаёт backend."
            )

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

delete_target = st.session_state.get("deleting_document")
if delete_target:
    if delete_target[0] == project.session_id:
        confirm_delete(*delete_target)
    else:
        close_delete_confirmation()

bulk_target = st.session_state.get("deleting_documents")
if bulk_target:
    if bulk_target[0] == project.session_id:
        confirm_bulk_delete(*bulk_target)
    else:
        close_bulk_confirmation()


def toggle_attachments() -> None:
    if not st.session_state.attachments_open:
        project.last_deletion = None
    else:
        cancel_document_selection()
    st.session_state.attachments_open = not st.session_state.attachments_open


if not st.session_state.attachments_open:
    with st.container(key="attachments_menu"):
        st.button(
            f"Документы · {len(project.documents)}",
            type="tertiary",
            on_click=toggle_attachments,
            key="open_attachments",
        )
if st.session_state.attachments_open:
    with st.container(key="attachments_panel"):
        render_documents()


def render_upload_report(report: UploadReport) -> None:
    st.caption(report.summary)
    with st.expander("Результаты загрузки"):
        labels = {
            "confirmed": "Загружено",
            "unconfirmed": "Не подтверждено",
            "not_sent": "Не отправлено",
        }
        for item in report.items:
            st.text(f"{item.filename} — {labels[item.status]}")
            if item.detail:
                st.caption(item.detail)
    if any(item.status == "unconfirmed" for item in report.items):
        st.warning(UNKNOWN_UPLOAD)
    for level, message in report.notices:
        getattr(st, level)(message)


with st.container(key="conversation"):
    st.caption(project.name)
    for entry in project.submissions:
        if not entry.text.strip() and not entry.filenames:
            continue
        with st.chat_message("user"):
            if entry.text:
                st.markdown(entry.text)
                st.caption("Текст не отправлен модели.")
            if len(entry.filenames) == 1:
                st.text(f"📎 {entry.filenames[0]}")
            elif entry.filenames:
                st.caption(f"Выбрано файлов: {len(entry.filenames)}")
        if entry.upload_report is not None:
            render_upload_report(entry.upload_report)
        elif entry.notices:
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
    file_type=["pdf", "docx", "xlsx", "zip"],
)
if submission is not None:
    if not submission.text.strip() and not submission.files:
        project.notices = [
            (
                "warning",
                "Пустое сообщение не отправлено. "
                "Если было выбрано вложение, оно не загрузилось. "
                "Выберите файл заново (лимит приёма: "
                f"{st.get_option('server.maxUploadSize')} МиБ).",
            )
        ]
        project.upload_epoch += 1
        st.rerun()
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
        notice = ("warning", "Текст не отправлен: диалог с моделью пока недоступен.")
        project.notices.append(notice)
        if submission.files and project.last_upload:
            project.last_upload.notices.append(notice)
    project.submissions.append(
        UserSubmission(
            text=submission.text.strip(),
            filenames=filenames,
            notices=tuple(project.notices),
            upload_report=project.last_upload if submission.files else None,
        )
    )
    project.notices.clear()
    st.rerun()
