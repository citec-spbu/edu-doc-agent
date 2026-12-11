"""Streamlit workspace: проекты, документы и диалог с системой проверки."""

from datetime import UTC, date, datetime, tzinfo
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

if __package__:
    from .api_client import APIClient, APIError
    from .archives import pack_documents, selected_download, short_filename
    from .chat_attachments import render_attachment_chips
    from .models import Document, Project, RunStatus, UploadReport, UserSubmission
    from .workspace import (
        UNKNOWN_UPLOAD,
        answer_question,
        apply_snapshot,
        cancel_run,
        delete_document,
        delete_documents,
        load_conversation,
        refresh_documents,
        refresh_run,
        start_run,
        upload_files,
    )
else:
    from api_client import APIClient, APIError
    from archives import pack_documents, selected_download, short_filename
    from chat_attachments import render_attachment_chips
    from models import Document, Project, RunStatus, UploadReport, UserSubmission
    from workspace import (
        UNKNOWN_UPLOAD,
        answer_question,
        apply_snapshot,
        cancel_run,
        delete_document,
        delete_documents,
        load_conversation,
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
    RunStatus.COMPLETED: "Завершён",
    RunStatus.FAILED: "Ошибка",
    RunStatus.CANCELLED: "Отменён",
}

PIN_STORAGE = st.components.v2.component(
    "project_pin_storage",
    js="""
    export default function(component) {
      const { data, setTriggerValue, parentElement } = component;
      const host = parentElement.host || parentElement;
      const key = 'edu-doc-agent:pinned-projects:v1';
      const marker = 'data-pins';
      const current = JSON.stringify(data.pins);
      const previous = host.getAttribute(marker);
      if (previous === null) {
        let pins = data.pins;
        try {
          const stored = JSON.parse(window.localStorage.getItem(key));
          if (Array.isArray(stored)) {
            pins = stored.filter(id => typeof id === 'string');
          }
        } catch {
          // The session remains usable with unavailable or malformed storage.
        }
        host.setAttribute(marker, JSON.stringify(pins));
        setTriggerValue('restored', pins);
      } else if (previous !== current) {
        host.setAttribute(marker, current);
        try {
          window.localStorage.setItem(key, current);
        } catch {
          // Keep the updated pins in the current session if storage is blocked.
        }
      }
    }
    """,
)

DRAWER_ESCAPE = st.components.v2.component(
    "attachments_drawer_escape",
    js="""
    export default function({ setTriggerValue }) {
      function onKeyDown(event) {
        if (event.key !== 'Escape' || event.repeat || event.defaultPrevented) return;
        // Let the frontmost dialog or menu handle Escape first.
        if (document.querySelector('[role="dialog"], [role="menu"], [role="listbox"]')) return;
        event.preventDefault();
        setTriggerValue('dismiss', true);
      }
      document.addEventListener('keydown', onKeyDown, true);
      return () => document.removeEventListener('keydown', onKeyDown, true);
    }
    """,
)

CHAT_SCROLL_DATE = st.components.v2.component(
    "chat_scroll_date",
    js="""
    export default function({ parentElement }) {
      const host = parentElement.host || parentElement;
      const viewport = host.closest('[class*="st-key-chat_viewport_"]');
      if (!viewport) return;

      const badge = document.createElement('div');
      badge.className = 'chat-scroll-date';
      badge.hidden = true;
      badge.setAttribute('aria-hidden', 'true');
      viewport.parentElement.append(badge);

      let frame = 0;
      let hideTimer;
      let lastScrollTop = viewport.scrollTop;

      function showDate() {
        frame = 0;
        const bounds = viewport.getBoundingClientRect();
        const header = document.querySelector('[data-testid="stHeader"]');
        const top = Math.max(bounds.top, header?.getBoundingClientRect().bottom ?? 0);
        let currentDay;
        for (const marker of viewport.querySelectorAll('.chat-day-marker')) {
          if (currentDay && marker.getBoundingClientRect().top > top + 8) break;
          currentDay = marker;
        }
        if (!currentDay || top + 8 >= bounds.bottom) return;

        badge.textContent = currentDay.textContent;
        badge.style.top = `${top + 8}px`;
        badge.style.left = `${bounds.left + bounds.width / 2}px`;
        badge.hidden = false;
        clearTimeout(hideTimer);
        hideTimer = setTimeout(() => { badge.hidden = true; }, 900);
      }

      function onScroll() {
        if (viewport.scrollTop === lastScrollTop) return;
        lastScrollTop = viewport.scrollTop;
        if (!frame) frame = requestAnimationFrame(showDate);
      }

      viewport.addEventListener('scroll', onScroll, { passive: true });
      return () => {
        viewport.removeEventListener('scroll', onScroll);
        cancelAnimationFrame(frame);
        clearTimeout(hideTimer);
        badge.remove();
      };
    }
    """,
)


def _aware(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _browser_timezone() -> tzinfo:
    timezone_name = st.context.timezone
    try:
        return ZoneInfo(timezone_name) if timezone_name else UTC
    except (ValueError, ZoneInfoNotFoundError):
        return UTC


def _local_time(moment: datetime) -> datetime:
    return _aware(moment).astimezone(_browser_timezone())


def _show_date(local_moment: datetime, previous_date: date | None) -> date:
    current_date = local_moment.date()
    if current_date != previous_date:
        st.markdown(
            f'<div class="chat-day-marker">{current_date:%d.%m.%Y}</div>',
            unsafe_allow_html=True,
        )
    return current_date


def select(project: Project) -> None:
    st.session_state.selected_session = project.session_id
    sync_url(project)


def sync_url(project: Project) -> None:
    st.query_params["session_id"] = project.session_id
    if project.run_id:
        st.query_params["run_id"] = project.run_id
    elif "run_id" in st.query_params:
        del st.query_params["run_id"]


def _toggle_project_pin(session_id: str) -> None:
    pinned = st.session_state.pinned_projects
    if session_id in pinned:
        pinned.remove(session_id)
    else:
        pinned.add(session_id)


def _render_sidebar_project(item: Project, *, pinned: bool = False) -> None:
    active_prefix = "active_" if item.session_id == st.session_state.selected_session else ""
    with st.container(key=f"project_row_{active_prefix}{item.session_id}"):
        name_column, edit_column, pin_column = st.columns(
            [7, 1, 1], vertical_alignment="center", gap="small"
        )
        if name_column.button(
            item.name,
            key=f"select_{item.session_id}",
            type="tertiary",
            width="stretch",
        ):
            item.documents_loaded = False
            select(item)
            st.rerun()
        if edit_column.button(
            "Редактировать проект",
            icon=":material/edit:",
            type="tertiary",
            key=f"edit_{item.session_id}",
        ):
            st.session_state.editing_project = item.session_id
        pin_label = "Открепить проект" if pinned else "Закрепить проект"
        pin_column.button(
            pin_label,
            icon=":material/push_pin:",
            type="primary" if pinned else "tertiary",
            key=f"pin_{item.session_id}",
            help=pin_label,
            on_click=_toggle_project_pin,
            args=(item.session_id,),
        )


def _project_group(item: Project, today: date, timezone: tzinfo) -> str:
    stamp = item.updated_at or item.created_at
    if stamp is None:
        return "Без даты"
    local_day = _aware(stamp).astimezone(timezone).date()
    age = (today - local_day).days
    if age <= 0:
        return "Сегодня"
    if age == 1:
        return "Вчера"
    if age <= 6:
        return "За последнюю неделю"
    if age <= 29:
        return "За последний месяц"
    return local_day.strftime("%Y-%m")


if "projects" not in st.session_state:
    try:
        projects = {item.session_id: Project.from_session(item) for item in api.sessions()}
    except APIError as exc:
        st.error(f"Не удалось загрузить список проектов. {exc}")
        st.button("Загрузить список снова")
        st.stop()
    requested = st.query_params.get("session_id")
    if requested and requested not in projects:
        st.warning("Проект из ссылки не найден.")
    latest = max(projects.values(), key=lambda item: item.sidebar_order, default=None)
    selected = requested if requested in projects else (latest.session_id if latest else None)
    st.session_state.projects = projects
    st.session_state.selected_session = selected

projects = st.session_state.projects
project = projects.get(st.session_state.selected_session)
st.session_state.setdefault("attachments_open", False)

st.html("<style>" + Path(__file__).with_name("layout.css").read_text(encoding="utf-8") + "</style>")
if st.session_state.attachments_open:
    st.html("""<style>
    @media (min-width: 901px) {
        [data-testid="stMainBlockContainer"] {
            padding-right: calc(340px + 2rem);
        }
    }
    </style>""")

project_error = None
if project is not None and not project.documents_loaded:
    try:
        snapshot = api.snapshot(project.session_id)
    except APIError as exc:
        project_error = f"Не удалось загрузить проект. {exc}"
    else:
        if snapshot is None:
            project_error = "Проект больше недоступен. Обновите страницу или выберите другой."
        else:
            apply_snapshot(project, snapshot)
if project is not None and project_error is None:
    sync_url(project)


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
        on_click=close_attachments,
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
                    f"{result.filename}: {'Удалено' if result.confirmed else 'Не подтверждено'}"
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
                    size = f"{document.size_bytes / 1024:.1f} КиБ"
                else:
                    size = f"{document.size_bytes / (1024 * 1024):.1f} МиБ"
                uploaded_at = _local_time(document.created_at).strftime("%d.%m.%Y %H:%M")
                st.caption(f"{size} · {uploaded_at}")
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
                done / total, text=f"Обработано: {done}/{total}, {short_filename(filename)}"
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
        edited_name = st.text_input("Название проекта", value=edited_project.name, max_chars=255)
        edited_description = st.text_area(
            "Описание проекта", value=edited_project.description, height=80
        )
        saved = st.form_submit_button("Сохранить")
    if saved:
        if edited_name.strip():
            try:
                updated = api.update_session(
                    session_id, edited_name.strip(), edited_description.strip()
                )
            except APIError as exc:
                st.error(f"Не удалось подтвердить сохранение проекта. {exc}")
            else:
                edited_project.apply_metadata(updated)
                close_project_editor()
                st.rerun()
        else:
            st.warning("Введите название проекта.")


if st.session_state.pop("close_create_project", False):
    st.session_state.create_project_open = False

with st.sidebar:
    with (
        st.container(key="new_project"),
        st.expander("＋ Новый проект", key="create_project_open", on_change="rerun"),
    ):
        with st.form("create-project", clear_on_submit=True):
            name = st.text_input(
                "Название ОП", placeholder="Например, Математика 2026", max_chars=255
            )
            st.caption("Нажмите Enter, чтобы отправить форму.")
            description = st.text_area("Описание", height=80)
            submitted = st.form_submit_button("Создать", type="primary", use_container_width=True)
        if submitted:
            if name.strip():
                try:
                    created = api.create_session(name.strip(), description.strip())
                except APIError as exc:
                    st.error(
                        f"Не удалось подтвердить создание проекта. {exc} "
                        "Обновите страницу и проверьте список перед повторной попыткой."
                    )
                else:
                    new_project = Project.from_session(created)
                    projects[new_project.session_id] = new_project
                    select(new_project)
                    st.session_state.close_create_project = True
                    st.rerun()
            else:
                st.warning("Введите название проекта.")

    pinned = st.session_state.setdefault("pinned_projects", set())
    pin_state = PIN_STORAGE(
        data={"pins": sorted(pinned)},
        key="project_pin_storage",
        on_restored_change=lambda: None,
    )
    restored = pin_state.get("restored")
    if isinstance(restored, list):
        pinned = {session_id for session_id in restored if isinstance(session_id, str)}
        st.session_state.pinned_projects = pinned

    timezone = _browser_timezone()
    today = datetime.now(timezone).date()
    ordered = sorted(projects.values(), key=lambda item: item.sidebar_order, reverse=True)
    pinned_items = [item for item in ordered if item.session_id in pinned]
    if pinned_items:
        st.caption("Закреплённые")
    grouped: dict[str, list[Project]] = {}
    for item in ordered:
        if item.session_id not in pinned:
            grouped.setdefault(_project_group(item, today, timezone), []).append(item)
    for item in pinned_items:
        _render_sidebar_project(item, pinned=True)
    recent = ("Сегодня", "Вчера", "За последнюю неделю", "За последний месяц")
    months = sorted(grouped.keys() - {*recent, "Без даты"}, reverse=True)
    for title in (*recent, *months, "Без даты"):
        items = grouped.get(title)
        if items:
            st.caption(title)
            for item in items:
                _render_sidebar_project(item)

    if project is None:
        st.caption("Создайте первый проект, чтобы начать работу.")
    else:
        if project.description:
            st.caption(project.description)

editing_project = st.session_state.get("editing_project")
if editing_project in projects:
    edit_project(editing_project)

if project is None:
    with st.container(key="conversation"):
        st.subheader("Создайте первый проект")
        st.caption(
            "Укажите название в левой панели. Документы и диалог будут связаны с этим проектом."
        )
    st.chat_input("Сообщение", disabled=True)
    st.stop()

if project_error:
    st.error(project_error)
    st.button("Загрузить проект снова")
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


def open_attachments() -> None:
    if not st.session_state.attachments_open:
        project.last_deletion = None
        st.session_state.attachments_open = True


def close_attachments() -> None:
    if st.session_state.attachments_open:
        cancel_document_selection()
        st.session_state.attachments_open = False


if not st.session_state.attachments_open:
    with st.container(key="attachments_menu"):
        st.button(
            f"Документы · {len(project.documents)}",
            icon=":material/folder_open:",
            type="tertiary",
            on_click=open_attachments,
            key="open_attachments",
        )
if st.session_state.attachments_open:
    with st.container(key="attachments_panel"):
        render_documents()
        DRAWER_ESCAPE(key="attachments_drawer_escape", on_dismiss_change=close_attachments)


def render_upload_report(report: UploadReport) -> None:
    st.caption(report.summary)
    with st.expander("Результаты загрузки"):
        labels = {
            "confirmed": "Загружено",
            "unconfirmed": "Не подтверждено",
            "not_sent": "Не отправлено",
        }
        for item in report.items:
            st.text(f"{item.filename}: {labels[item.status]}")
            if item.detail:
                st.caption(item.detail)
    if any(item.status == "unconfirmed" for item in report.items):
        st.warning(UNKNOWN_UPLOAD)
    for level, message in report.notices:
        getattr(st, level)(message)


def render_user_message(
    text: str, local_moment: datetime, upload: UserSubmission | None = None
) -> None:
    with st.chat_message("user"):
        if upload and upload.filenames:
            render_attachment_chips(
                upload.filenames, key=f"chat_attachments_{upload.id}", on_open=open_attachments
            )
        if text:
            st.markdown(text)
        st.caption(local_moment.strftime("%H:%M"))
    if upload and upload.upload_report is not None:
        render_upload_report(upload.upload_report)
    elif upload:
        for level, message in upload.notices:
            getattr(st, level)(message)


# Вид запроса система определяет по тексту.
QUICK_REQUESTS = [
    ("Проверить документы", "Проверь все загруженные документы", True),
    ("Проверить и исправить", "Проверь документы и исправь найденные нарушения", True),
    ("Что умеет система", "Что ты умеешь и какие документы можно проверить?", False),
]
ASSISTANT_AVATAR = ":material/auto_awesome:"
BUSY = {RunStatus.QUEUED, RunStatus.RUNNING}


def render_files(documents: list[Document]) -> None:
    """Протокол проверки и исправленные документы запуска: кнопки скачивания."""
    with st.container(horizontal=True, key=f"files_{documents[0].run_id}", wrap=True):
        for document in documents:
            if document.id not in project.downloads:
                try:
                    project.downloads[document.id] = api.download(project.session_id, document.id)
                except APIError:
                    pass
            label = "Протокол" if document.kind == "check_protocol" else "Исправленный документ"
            st.download_button(
                f"{label}: {short_filename(document.filename)}",
                project.downloads.get(document.id, b""),
                file_name=document.filename,
                mime=document.content_type,
                icon=":material/description:",
                key=f"output_{project.session_id}_{document.id}",
                on_click="ignore",
                disabled=document.id not in project.downloads,
                help=document.filename,
            )


def send(message: str) -> str | None:
    run_id = start_run(project, api, message)
    sync_url(project)
    return run_id


def render_empty_state() -> None:
    with st.container(key="empty_state"):
        st.markdown(f"## Чем помочь с «{escape(project.name)}»?")
        st.caption(
            "Прикрепите документы программы в поле ввода, затем попросите проверить их, "
            "задайте вопрос или попросите внести изменения."
        )
        with st.container(horizontal=True, key="quick_requests", wrap=True):
            for label, message, needs_documents in QUICK_REQUESTS:
                if st.button(
                    label,
                    key=f"quick_{label}",
                    disabled=needs_documents and not project.documents,
                    help="Сначала прикрепите документы" if needs_documents else None,
                ):
                    send(message)
                    st.rerun()


def render_question(question) -> None:
    st.markdown(question.question)
    if question.options:
        with st.container(horizontal=True, key=f"options_{question.question_id}", wrap=True):
            for index, option in enumerate(question.options):
                kind = "primary" if index == 0 and question.type == "confirmation" else "secondary"
                if st.button(option, key=f"option_{question.question_id}_{index}", type=kind):
                    answer_question(project, api, option)
                    st.rerun()
        st.caption("Или напишите свой ответ в поле ввода.")


@st.fragment(run_every="2s" if project.run and project.run.status in BUSY else None)
def render_active_run(last_visible_date: date | None) -> None:
    run = project.run
    if run is None:
        return
    poll_error = None
    if run.status in BUSY:
        try:
            refresh_run(project, api)
        except APIError as exc:
            poll_error = exc  # следующий опрос повторит
        if project.run.status not in BUSY:
            load_conversation(project, api)
            st.rerun()
    run = project.run
    if run.status in BUSY or run.status == RunStatus.WAITING_FOR_INPUT:
        question = run.question if run.status == RunStatus.WAITING_FOR_INPUT else None
        question_time = (run.updated_at or run.created_at) if question is not None else None
        local_question_time = _local_time(question_time) if question_time is not None else None
        if local_question_time is not None:
            _show_date(local_question_time, last_visible_date)
        with st.chat_message("assistant", avatar=ASSISTANT_AVATAR):
            if question is not None:
                render_question(question)
                if local_question_time is not None:
                    st.caption(local_question_time.strftime("%H:%M"))
            else:
                st.markdown(
                    '<div class="thinking"><span></span><span></span><span></span></div>',
                    unsafe_allow_html=True,
                )
                st.caption(f"{STATUS_LABELS[run.status]}…")
                if poll_error is not None:
                    st.error(
                        f"Статус не обновлён; последнее известное состояние сохранено. {poll_error}"
                    )
            if st.button(
                "Остановить",
                icon=":material/stop_circle:",
                type="tertiary",
                key=f"cancel_{run.run_id}",
            ):
                cancel_run(project, api)
                st.rerun()
    elif run.status == RunStatus.FAILED:
        st.error(run.error_message or "Запрос завершился с ошибкой. Попробуйте ещё раз.")
    elif run.status == RunStatus.CANCELLED:
        st.caption("Запрос остановлен.")


# Keep the scrollport collapsed until layout.css gives it the available height.
with (
    st.container(
        key=f"chat_viewport_{project.session_id}", height=1, border=False, autoscroll=False
    ),
    st.container(key="conversation"),
):
    timezone = _browser_timezone()
    initial_message_runs = {
        m.run_id for m in project.messages if m.role == "user" and m.sequence == 0
    }
    attachments_by_run = {
        entry.run_id: entry for entry in project.submissions if entry.run_id in initial_message_runs
    }
    timeline = [(_aware(m.created_at), 0, m) for m in project.messages]
    timeline += [
        (_aware(entry.created_at), 1, entry)
        for entry in project.submissions
        if entry.run_id not in attachments_by_run
        and (entry.filenames or entry.upload_report is not None or entry.notices)
    ]
    timeline.sort(key=lambda item: (item[0], item[1]))
    last_assistant_message_ids = {m.run_id: m.id for m in project.messages if m.role == "assistant"}
    current = project.run.run_id if project.run else None
    # последняя реплика пользователя в прошлом запуске без ответа: запрос не выполнен
    unanswered = {
        m.run_id: m.id for m in project.messages if m.role == "user" and m.run_id != current
    }
    if not timeline and project.run is None:
        render_empty_state()
    previous_date = None
    for timestamp, _, entry in timeline:
        local_moment = timestamp.astimezone(timezone)
        previous_date = _show_date(local_moment, previous_date)
        if isinstance(entry, UserSubmission):
            render_user_message(entry.text, local_moment, entry)
            continue
        if entry.role == "user":
            upload = attachments_by_run.get(entry.run_id) if entry.sequence == 0 else None
            render_user_message(entry.content, local_moment, upload)
            if (
                entry.run_id not in last_assistant_message_ids
                and unanswered.get(entry.run_id) == entry.id
            ):
                st.caption("Ответа нет: запрос не выполнен или остановлен.")
            continue
        with st.chat_message("assistant", avatar=ASSISTANT_AVATAR):
            st.markdown(entry.content)
            st.caption(local_moment.strftime("%H:%M"))
            if last_assistant_message_ids[entry.run_id] == entry.id:
                files = [doc for doc in project.outputs if doc.run_id == entry.run_id]
                if files:
                    render_files(files)
    # файлы запуска без ответа в диалоге (например, остановленного после исправления)
    orphans = sorted(
        {doc.run_id for doc in project.outputs} - last_assistant_message_ids.keys() - {None}
    )
    for run_id in orphans:
        with st.chat_message("assistant", avatar=ASSISTANT_AVATAR):
            render_files([doc for doc in project.outputs if doc.run_id == run_id])
    render_active_run(previous_date)
    if project.notices:
        for level, message in project.notices:
            getattr(st, level)(message)
    st.markdown('<span class="chat-history-end" hidden></span>', unsafe_allow_html=True)
    if previous_date is not None or project.run is not None:
        CHAT_SCROLL_DATE(key=f"chat_scroll_date_{project.session_id}")

waiting = project.run is not None and project.run.status == RunStatus.WAITING_FOR_INPUT
busy = project.run is not None and project.run.status in BUSY
if waiting:
    placeholder = "Ответьте на вопрос или напишите свой вариант…"
elif busy:
    placeholder = "Дождитесь ответа…"
else:
    placeholder = "Попросите проверить документы, задайте вопрос или попросите изменить…"
# At the root of the app, chat_input is natively pinned to the viewport bottom.
submission = st.chat_input(
    placeholder,
    key=f"attachments_{project.session_id}_{project.upload_epoch}",
    accept_file=False if waiting else "multiple",
    file_type=["pdf", "docx", "xlsx", "zip"],
    disabled=busy,
)
if submission is not None:
    text = (submission if isinstance(submission, str) else submission.text).strip()
    files = [] if isinstance(submission, str) else submission.files
    if not text and not files:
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
    upload = None
    if files:
        upload_files(
            project,
            api,
            (
                (file.name, file.getvalue(), file.type or "application/octet-stream")
                for file in files
            ),
        )
        upload = UserSubmission(
            text=text,
            filenames=tuple(file.name for file in files),
            notices=tuple(project.notices),
            upload_report=project.last_upload,
        )
        project.submissions.append(upload)
        project.notices.clear()
    else:
        project.notices.clear()
        project.upload_epoch += 1
    if text and waiting:
        answer_question(project, api, text)
    elif text:
        run_id = send(text)
        if upload:
            upload.run_id = run_id
    st.rerun()
