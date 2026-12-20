"""Streamlit workspace: проекты, документы и диалог с системой проверки."""

from datetime import UTC, date, datetime, tzinfo
from functools import partial
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

if __package__:
    from .api_client import APIClient, APIError
    from .archives import pack_documents, selected_download, short_filename
    from .chat_attachments import render_attachment_chips
    from .chat_menu import chat_menu
    from .models import Document, Message, Project, Question, RunStatus, reconcile_projects
    from .progress import follow
    from .upload_notices import emit_upload_notice, render_upload_notices
    from .version_diff import show_versions
    from .workspace import (
        add_files_to_message,
        answer_question,
        apply_snapshot,
        can_start_saved_message,
        cancel_run,
        check_message_uploads,
        delete_document,
        delete_documents,
        load_conversation,
        refresh_documents,
        replace_rejected_zip,
        retry_message_upload,
        retry_pending_message,
        start_run,
        submit_message,
    )
else:
    from api_client import APIClient, APIError
    from archives import pack_documents, selected_download, short_filename
    from chat_attachments import render_attachment_chips
    from chat_menu import chat_menu
    from models import Document, Message, Project, Question, RunStatus, reconcile_projects
    from progress import follow
    from upload_notices import emit_upload_notice, render_upload_notices
    from version_diff import show_versions
    from workspace import (
        add_files_to_message,
        answer_question,
        apply_snapshot,
        can_start_saved_message,
        cancel_run,
        check_message_uploads,
        delete_document,
        delete_documents,
        load_conversation,
        refresh_documents,
        replace_rejected_zip,
        retry_message_upload,
        retry_pending_message,
        start_run,
        submit_message,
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

BUSY = {RunStatus.QUEUED, RunStatus.RUNNING}
WORKSPACE_REFRESH_MS = 2000
WORKSPACE_REFRESH = st.components.v2.component(
    "workspace_refresh",
    js="""
    export default function({ data, setTriggerValue }) {
      let lastRefresh = -Infinity;
      function refresh() {
        const now = performance.now();
        // A return to the tab can deliver both focus and visibility events.
        if (document.hidden || now - lastRefresh < 250) return;
        lastRefresh = now;
        setTriggerValue("refresh", true);
      }
      const timer = setInterval(refresh, data.intervalMs);
      document.addEventListener("visibilitychange", refresh);
      window.addEventListener("focus", refresh);
      return () => {
        clearInterval(timer);
        document.removeEventListener("visibilitychange", refresh);
        window.removeEventListener("focus", refresh);
      };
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
        const popup = '[role="dialog"], [role="menu"], [role="listbox"]';
        const expandedChatMenu = '.chat-menu-trigger[aria-expanded="true"]';
        if (document.querySelector(popup) ||
            event.composedPath().some(el => el.matches?.(popup + ', ' + expandedChatMenu))) return;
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

# The native chat input submits its text only on Send. Keep the draft picker
# and save the text separately before the native widget is disposed.
DRAFT_COMPOSER = st.components.v2.component(
    "draft_composer",
    js="""
    export default function({ parentElement, data, setStateValue }) {
      const host = parentElement.host || parentElement;
      const composer = host.closest(".st-key-message_composer");
      if (!composer) return;
      const mount = Symbol.for("edu-doc-agent.draft-composer");
      composer[mount]?.();

      let savedText = data.text;
      let fileSend, nativeSend;
      const input = () => composer.querySelector("[data-testid=stChatInputTextArea]");
      const picker = () => composer.querySelector(
        '[class*="st-key-draft_picker_"]:has(.active-draft-picker)' +
        ' [data-testid="stFileUploaderDropzoneInput"]'
      );

      function saveText() {
        const text = input()?.value;
        if (text !== undefined && text !== savedText) {
          savedText = text;
          setStateValue("text", text);
        }
      }

      function openPicker(event) {
        if (!event.target.closest("[data-testid=stChatInputFileUploadButton]")) return;
        const fileInput = picker();
        if (!fileInput || fileInput.disabled) return;
        event.preventDefault();
        event.stopPropagation();
        saveText();
        fileInput.click();
      }

      function dropFiles(event) {
        const files = event.dataTransfer?.files;
        if (!files?.length) return;
        if (!data.attachmentsAllowed) {
          event.preventDefault();
          event.stopPropagation();
          return;
        }
        const fileInput = picker();
        if (!fileInput || fileInput.disabled) return;
        event.preventDefault();
        event.stopPropagation();
        saveText();
        fileInput.files = files;
        fileInput.dispatchEvent(new Event("change", { bubbles: true }));
      }

      function pasteFiles(event) {
        if (!data.attachmentsAllowed && event.clipboardData?.files.length) {
          event.stopPropagation();
        }
      }

      function restoreSend() {
        fileSend?.remove();
        if (nativeSend) nativeSend.hidden = false;
        fileSend = nativeSend = undefined;
      }

      function updateSend() {
        const upload = composer.querySelector("[data-testid=stChatInputFileUploadButton]");
        if (upload) upload.hidden = !data.attachmentsAllowed;
        const button = composer.querySelector("[data-testid=stChatInputSubmitButton]");
        if (!data.filesOnlyAllowed || !button?.disabled) {
          restoreSend();
        } else if (button !== nativeSend) {
          restoreSend();
          nativeSend = button;
          fileSend = button.cloneNode(true);
          fileSend.disabled = false;
          fileSend.removeAttribute("data-testid");
          fileSend.setAttribute("aria-label", "Отправить файлы");
          fileSend.addEventListener("click", () => {
            saveText();
            composer.querySelector(".st-key-draft_send button")?.click();
          });
          button.hidden = true;
          button.after(fileSend);
        }
      }

      function onBlur(event) {
        if (event.target === input()) saveText();
      }

      function beforeChatSwitch(event) {
        if (event.target.closest('[data-testid="stSidebar"] [class*="st-key-select_"] button')) {
          saveText();
        }
      }

      function sendFilesWithEnter(event) {
        if (event.target !== input() || event.key !== "Enter" || event.shiftKey ||
            event.isComposing || !fileSend) return;
        event.preventDefault();
        event.stopPropagation();
        fileSend.click();
      }

      composer.addEventListener("blur", onBlur, true);
      composer.addEventListener("click", openPicker, true);
      composer.addEventListener("drop", dropFiles, true);
      composer.addEventListener("paste", pasteFiles, true);
      composer.addEventListener("keydown", sendFilesWithEnter, true);
      document.addEventListener("click", beforeChatSwitch, true);
      const observer = new MutationObserver(updateSend);
      observer.observe(composer, {
        childList: true, subtree: true, attributes: true, attributeFilter: ["disabled"]
      });
      updateSend();
      function dispose() {
        observer.disconnect();
        restoreSend();
        composer.removeEventListener("blur", onBlur, true);
        composer.removeEventListener("click", openPicker, true);
        composer.removeEventListener("drop", dropFiles, true);
        composer.removeEventListener("paste", pasteFiles, true);
        composer.removeEventListener("keydown", sendFilesWithEnter, true);
        document.removeEventListener("click", beforeChatSwitch, true);
        if (composer[mount] === dispose) delete composer[mount];
      }
      composer[mount] = dispose;
      return dispose;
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


def _save_composer_text(item: Project, text: str) -> None:
    if text != item.draft_text and item.draft_message_id in item.pending_messages:
        item.draft_message_id = None
        item.draft_message_saved = False
        item.draft_upload_ids.clear()
    item.draft_text = text


def _remember_composer_text(session_id: str, bridge_key: str) -> None:
    item = projects.get(session_id)
    if item is None or bridge_key != f"draft_bridge_{session_id}_{item.upload_epoch}":
        return
    text = st.session_state.get(bridge_key, {}).get("text")
    if isinstance(text, str):
        _save_composer_text(item, text)


def _save_composer_files(session_id: str, key: str) -> None:
    item = projects.get(session_id)
    if item is None or key != f"composer_files_{session_id}_{item.draft_picker_epoch}":
        return
    files = [
        (file.name, file.getvalue(), file.type or "application/octet-stream")
        for file in (st.session_state.get(key) or [])
    ]
    if files != item.draft_files and item.draft_message_id in item.pending_messages:
        item.draft_message_id = None
        item.draft_message_saved = False
        item.draft_upload_ids.clear()
    item.draft_files = files


def sync_url(project: Project) -> None:
    st.query_params["session_id"] = project.session_id
    if project.run_id:
        st.query_params["run_id"] = project.run_id
    elif "run_id" in st.query_params:
        del st.query_params["run_id"]


def _toggle_project_pin(session_id: str) -> None:
    item = projects[session_id]
    try:
        updated = api.update_pin(session_id, not item.pinned)
    except APIError as exc:
        st.session_state.pin_error = "Не удалось изменить закрепление чата. Попробуйте ещё раз."
        if exc.status == 404:
            _clear_selected_project(session_id)
            projects.pop(session_id, None)
            st.rerun()
    else:
        item.apply_metadata(updated)


def _render_sidebar_project(item: Project) -> None:
    active_prefix = "active_" if item.session_id == st.session_state.selected_session else ""
    with st.container(key=f"project_row_{active_prefix}{item.session_id}"):
        columns = st.columns(
            [7, 1] if item.archived else [7, 1, 1], vertical_alignment="center", gap="small"
        )
        name_column, menu_column = columns[:2]
        if name_column.button(
            item.name,
            key=f"select_{item.session_id}",
            type="tertiary",
            width="stretch",
        ):
            item.documents_loaded = False
            select(item)
            st.rerun()
        with menu_column:
            action = chat_menu(item.session_id, archived=item.archived, active=item.active)
        if action == "edit":
            st.session_state.editing_project = item.session_id
        elif action in {"archive", "restore"}:
            _change_project_visibility(item.session_id, archived=action == "archive")
            st.rerun()
        elif action == "delete":
            st.session_state.confirming_chat_deletion = item.session_id
        pin_label = "Открепить чат" if item.pinned else "Закрепить чат"
        if not item.archived:
            columns[2].button(
                pin_label,
                icon=":material/push_pin:",
                type="primary" if item.pinned else "tertiary",
                key=f"pin_{item.session_id}",
                wrap=True,
                on_click=_toggle_project_pin,
                args=(item.session_id,),
            )


def _clear_selected_project(session_id: str) -> None:
    item = projects.get(session_id)
    if item is not None:
        message_ids = {message.id for message in item.messages}
        upload_ids = {
            attachment.attachment_id
            for message in item.messages
            for attachment in message.attachments
        } | {
            upload.upload_id
            for message in item.messages
            for attachment in message.attachments
            for upload in attachment.items
        }
        item.documents = []
        item.documents_loaded = False
        item.messages = []
        item.outputs = []
        item.downloads.clear()
        item.run = None
        item.run_id = None
        item.selected_documents.clear()
        item.selection_mode = False
        for key in list(st.session_state):
            if isinstance(key, str) and (
                any(message_id in key for message_id in message_ids)
                or any(upload_id in key for upload_id in upload_ids)
            ):
                st.session_state.pop(key, None)
    st.session_state.upload_details_message_id = None
    if st.session_state.get("selected_session") == session_id:
        st.session_state.selected_session = None
        st.session_state.pop("attachments_open", None)
        st.session_state.pop("deleting_document", None)
        st.session_state.pop("deleting_documents", None)
        for key in list(st.session_state):
            if (
                isinstance(key, str)
                and session_id in key
                and key.startswith(("chat_attachments_", "attachments_"))
            ):
                st.session_state.pop(key, None)
        st.query_params.clear()


def _change_project_visibility(session_id: str, *, archived: bool) -> None:
    change = api.archive_session if archived else api.restore_session
    action = "архивировать" if archived else "восстановить"
    expected_status = "archived" if archived else "active"
    try:
        updated = change(session_id)
    except APIError as exc:
        if exc.status != 404:
            st.session_state.project_action_error = f"Не удалось {action} чат. {exc}"
            return
        # A missing action route also returns 404 on an older API.
        try:
            updated = api.snapshot(session_id)
        except APIError:
            st.session_state.project_action_error = (
                f"Не удалось {action} чат. API вернул HTTP 404, а состояние чата не подтверждено."
            )
            return
        if updated is None:
            _clear_selected_project(session_id)
            projects.pop(session_id, None)
            return
        if updated.status != expected_status:
            st.session_state.project_action_error = (
                f"Не удалось {action} чат. Запущенный API вернул HTTP 404 для этой операции."
            )
            return
    if updated.session_id != session_id or updated.status != expected_status:
        st.session_state.project_action_error = (
            f"Не удалось {action} чат. API не подтвердил новый статус."
        )
        return
    _clear_selected_project(session_id)
    projects[session_id] = Project.from_session(updated)


def _delete_project(session_id: str) -> None:
    try:
        api.delete_session(session_id)
    except APIError as exc:
        if exc.status == 404:
            _clear_selected_project(session_id)
            projects.pop(session_id, None)
            return
        st.session_state.project_action_error = str(exc)
    else:
        _clear_selected_project(session_id)
        projects.pop(session_id, None)


@st.dialog("Удалить чат без возможности восстановления?")
def confirm_delete_project(session_id: str) -> None:
    st.write(f"Чат «{projects[session_id].name}» будет мягко удалён и исчезнет из списка.")
    with st.container(horizontal=True, horizontal_alignment="distribute", wrap=False):
        if st.button("Отмена", key="cancel_project_delete"):
            st.rerun()
        if st.button("Удалить чат", type="primary", key="confirm_project_delete"):
            _delete_project(session_id)
            st.rerun()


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
        st.query_params.clear()
    latest = max(projects.values(), key=lambda item: item.sidebar_order, default=None)
    selected = requested if requested in projects else (latest.session_id if latest else None)
    st.session_state.projects = projects
    st.session_state.selected_session = selected

projects = st.session_state.projects


def refresh_sidebar() -> bool:
    try:
        sessions = api.sessions(known_ids=projects.keys())
    except APIError as exc:
        message = f"Список чатов не обновлён; последнее известное состояние сохранено. {exc}"
        st.session_state.workspace_sidebar_error = message
        st.error(message)
        return False
    had_sidebar_error = st.session_state.pop("workspace_sidebar_error", None) is not None

    listed_ids = {session.session_id for session in sessions if session.status != "deleted"}
    confirmed_missing = projects.keys() - listed_ids
    removed, changed = reconcile_projects(projects, sessions, confirmed_missing=confirmed_missing)
    selected_session = st.session_state.get("selected_session")
    if selected_session in removed:
        _clear_selected_project(selected_session)
        st.session_state.selected_session = None
        st.query_params.clear()
    return changed or had_sidebar_error


@st.fragment(key="synchronize_workspace")
def synchronize_workspace() -> None:
    # Streamlit can batch widget updates from different fragments into one rerun.
    event = WORKSPACE_REFRESH(
        key="workspace_refresh",
        data={"intervalMs": WORKSPACE_REFRESH_MS},
        height=1,
        on_refresh_change=lambda: None,
    )
    if not event.get("refresh"):
        return
    changed = refresh_sidebar()
    selected = projects.get(st.session_state.selected_session)
    if selected is not None:
        try:
            snapshot = api.snapshot(selected.session_id)
        except APIError as exc:
            st.error(f"Диалог не обновлён; последнее известное состояние сохранено. {exc}")
        else:
            if snapshot is not None:
                changed = apply_snapshot(selected, snapshot) or changed
    if changed:
        st.rerun()


project = projects.get(st.session_state.selected_session)
st.session_state.setdefault("attachments_open", False)

styles = "\n".join(
    Path(__file__).with_name(filename).read_text(encoding="utf-8")
    for filename in ("layout.css", "composer_attachments.css")
)
st.html(f"<style>{styles}</style>")
render_upload_notices()
sidebar_error = st.session_state.get("workspace_sidebar_error")
if sidebar_error:
    st.error(sidebar_error)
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
            _clear_selected_project(project.session_id)
            projects.pop(project.session_id, None)
            st.rerun()
        else:
            apply_snapshot(project, snapshot)
if project is not None and project_error is None:
    sync_url(project)

progress_key = None
progress_version = None
if project and not project_error and project.run and project.run.status in BUSY:
    progress_key = (project.session_id, project.run.run_id)
    progress_version = (project.run.status, project.run.updated_at)
if st.session_state.get("finished_progress") == (progress_key, progress_version):
    # A failed or stale terminal snapshot leaves the old busy run visible until polling catches up.
    progress_key = None
else:
    st.session_state.pop("finished_progress", None)
subscription = follow(st.session_state.get("run_progress"), api, progress_key, progress_version)
# Session state writes can interrupt this run. Never start an unowned reader.
st.session_state.run_progress = subscription
if subscription is not None:
    subscription.start()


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
        help="Выбрать",
        on_click=toggle_document_selection,
        disabled=not project.documents,
    )
    close.button(
        "Закрыть прикреплённые документы",
        icon=":material/close:",
        type="tertiary",
        help="Закрыть прикреплённые документы",
        on_click=close_attachments,
        key="close_attachments",
    )
    if refresh.button(
        "Обновить список",
        icon=":material/refresh:",
        type="tertiary",
        key=f"refresh_{project.session_id}",
        help="Обновить список",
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
            generated_selected = any(
                doc.id in project.selected_documents and doc.kind != "input"
                for doc in project.documents
            )
            if trash.button(
                "Удалить выбранные",
                icon=":material/delete:",
                type="tertiary",
                help=(
                    "Сгенерированные файлы нельзя удалить"
                    if generated_selected
                    else "Удалить выбранные"
                ),
                disabled=(
                    project.active
                    or project.archived
                    or not project.selected_documents
                    or generated_selected
                ),
                key="delete_selected",
            ):
                chosen = [
                    (doc.id, doc.filename)
                    for doc in project.documents
                    if doc.id in project.selected_documents and doc.kind == "input"
                ]
                st.session_state.deleting_documents = (project.session_id, chosen)
                st.rerun()
        if project.active:
            st.caption("Дождитесь завершения запуска")
    if project.last_deletion and any(
        not result.confirmed for result in project.last_deletion.items
    ):
        st.caption(project.last_deletion.summary)
        with st.expander("Результаты удаления"):
            for result in project.last_deletion.items:
                st.text(
                    f"{result.filename}: {'Удалено' if result.confirmed else 'Не подтверждено'}"
                )
                if result.detail:
                    st.caption(result.detail)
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
            selectable = document.kind == "input"
            if project.selection_mode:
                check, name = st.columns([1, 7], vertical_alignment="center", gap="small")
                key = f"selected_{project.session_id}_{project.selection_revision}_{document.id}"
                check.checkbox(
                    f"Выбрать {document.filename}",
                    label_visibility="collapsed",
                    value=document.id in project.selected_documents,
                    key=key,
                    on_change=update_document_selection,
                    args=(project.session_id, document.id, key),
                )
            elif selectable:
                name, compare, download, delete = st.columns(
                    [6, 1, 1, 1], vertical_alignment="center", gap="small"
                )
            elif document.kind == "corrected_document":
                name, compare, download = st.columns(
                    [6, 1, 1], vertical_alignment="center", gap="small"
                )
            else:
                name, download = st.columns([6, 1], vertical_alignment="center", gap="small")
            with name:
                filename = document.filename
                middle = len(filename) // 2
                generated_badge = (
                    '<div class="generated-badge">Сгенерирован</div>' if not selectable else ""
                )
                st.markdown(
                    generated_badge
                    + '<div class="attachment-filename">'
                    + f"<span><bdi>{escape(filename[:middle])}</bdi></span>"
                    + f'<span dir="rtl"><bdi>{escape(filename[middle:])}</bdi></span>'
                    + "</div>",
                    unsafe_allow_html=True,
                    help=filename,
                )
                if document.size_bytes < 1024 * 1024:
                    size = f"{document.size_bytes / 1024:.1f} КиБ"
                else:
                    size = f"{document.size_bytes / (1024 * 1024):.1f} МиБ"
                uploaded_at = _local_time(document.created_at).strftime("%d.%m.%Y %H:%M")
                st.caption(f"{size} · {uploaded_at}")
            if not project.selection_mode:
                if document.kind in ("input", "corrected_document") and compare.button(
                    "Сравнить версии",
                    key=f"versions_{document.id}",
                    help="Сравнить версии",
                    icon=":material/difference:",
                    type="tertiary",
                ):
                    show_versions(api, project.session_id, document.id)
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
            if (
                not project.selection_mode
                and selectable
                and delete.button(
                    "Удалить",
                    icon=":material/delete:",
                    type="tertiary",
                    help=f"Удалить {document.filename}",
                    key=f"delete_{project.session_id}_{document.id}",
                    disabled=project.active or project.archived,
                )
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
    for doc_id, filename in list(project.pending_deletes.items()) if not project.archived else []:
        st.warning(f"Неподтверждённое удаление: {filename}")
        if st.button("Повторить удаление", key=f"retry_{project.session_id}_{doc_id}"):
            if delete_document(project, api, doc_id, filename):
                emit_delete_notice(1)
            st.rerun()


def emit_delete_notice(count: int) -> None:
    if count:
        emit_upload_notice(False, "Файл удалён." if count == 1 else "Файлы удалены.")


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
        confirmed = st.button(
            "Удалить", key="confirm_bulk_delete", disabled=target.active, shortcut="Enter"
        )
    if confirmed:
        bar = st.progress(0, text=f"Обработано: 0/{len(chosen)}")

        def update_progress(done: int, total: int, filename: str) -> None:
            bar.progress(
                done / total, text=f"Обработано: {done}/{total}, {short_filename(filename)}"
            )

        report = delete_documents(target, api, chosen, progress=update_progress)
        if report:
            emit_delete_notice(sum(item.confirmed for item in report.items))
        close_bulk_confirmation()
        st.rerun()


@st.dialog("Удалить документ?", on_dismiss=close_delete_confirmation)
def confirm_delete(session_id: str, doc_id: str, filename: str) -> None:
    target = projects[session_id]
    st.write("Будет удалён документ проекта:")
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
        confirmed = st.button(
            "Удалить", key="confirm_single_delete", disabled=target.active, shortcut="Enter"
        )
    if confirmed:
        if delete_document(target, api, doc_id, filename):
            emit_delete_notice(1)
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

    timezone = _browser_timezone()
    today = datetime.now(timezone).date()
    ordered = sorted(
        (item for item in projects.values() if not item.archived),
        key=lambda item: item.sidebar_order,
        reverse=True,
    )
    pinned_items = [item for item in ordered if item.pinned and not item.archived]
    if pinned_items:
        st.caption("Закреплённые")
    grouped: dict[str, list[Project]] = {}
    for item in ordered:
        if not item.pinned or item.archived:
            grouped.setdefault(_project_group(item, today, timezone), []).append(item)
    for item in pinned_items:
        _render_sidebar_project(item)
    recent = ("Сегодня", "Вчера", "За последнюю неделю", "За последний месяц")
    months = sorted(grouped.keys() - {*recent, "Без даты"}, reverse=True)
    for title in (*recent, *months, "Без даты"):
        items = grouped.get(title)
        if items:
            st.caption(title)
            for item in items:
                _render_sidebar_project(item)
    archived_items = sorted(
        (item for item in projects.values() if item.archived),
        key=lambda item: item.sidebar_order,
        reverse=True,
    )
    if archived_items:
        with st.container(key="sidebar_archive", gap=None):
            with st.expander("Архив", expanded=False):
                for item in archived_items:
                    _render_sidebar_project(item)

    if st.session_state.get("project_action_error"):
        st.error(st.session_state.pop("project_action_error"))
    if st.session_state.get("pin_error"):
        st.error(st.session_state.pop("pin_error"))

editing_project = st.session_state.get("editing_project")
if editing_project in projects:
    edit_project(editing_project)

deleting_project = st.session_state.pop("confirming_chat_deletion", None)
if deleting_project in projects:
    confirm_delete_project(deleting_project)

if project is None:
    with st.container(key="conversation"):
        st.subheader("Создайте проект")
        st.caption(
            "Укажите название в левой панели. Документы и диалог будут связаны с этим проектом."
        )
    st.chat_input("Сообщение", disabled=True)
    synchronize_workspace()
    st.stop()

if project.archived:
    st.info("Этот чат находится в архиве и доступен только для чтения.")

if project_error:
    st.error(project_error)
    st.button("Загрузить проект снова")
    synchronize_workspace()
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


def render_saved_message_start(message_id: str, label: str) -> None:
    if not project.archived and st.button(
        label, key=f"retry_start_{message_id}", disabled=project.active
    ):
        project.notices.clear()
        check_message_uploads(project, api, message_id)
        st.rerun()


def render_user_message(message: Message, local_moment: datetime) -> None:
    with st.chat_message("user"):
        if message.attachments:
            render_attachment_chips(
                message.attachments,
                key=f"chat_attachments_{message.id}",
                on_open=open_attachments,
            )
        if message.content:
            st.markdown(message.content)
        st.caption(local_moment.strftime("%H:%M"))
        if can_start_saved_message(message):
            render_saved_message_start(message.id, "Запустить")
        if message.attachments:
            items = [i for a in message.attachments for i in a.items]
            bad = [i for i in items if i.status in {"unknown", "rejected"}]
            awaiting_files = message.run_id is None and not any(
                i.status == "uploaded" for i in items
            )
            if bad or awaiting_files or any(i.status == "skipped" for i in items):
                label = (
                    "⚠ Загрузка требует проверки"
                    if bad or awaiting_files
                    else "⚠ Есть пропущенные файлы"
                )
                if st.button(label, key=f"upload_indicator_{message.id}"):
                    st.session_state.upload_details_message_id = message.id
                    st.rerun()
            if st.session_state.get("upload_details_message_id") == message.id:
                with st.container(border=True, key=f"upload_details_panel_{message.id}"):
                    st.markdown("**Результаты загрузки**")
                    for archive_name, filename, status, detail in [
                        (a.filename, i.filename, i.status, i.detail)
                        for a in message.attachments
                        for i in a.items
                    ]:
                        label = {
                            "uploaded": "Загружен",
                            "unknown": "Исход неизвестен",
                            "rejected": "Отклонён",
                            "skipped": "Пропущен",
                        }.get(status, status)
                        st.text(f"{filename} ({archive_name}): {label}")
                        if detail:
                            st.caption(detail)
                    if bad and not project.archived:
                        retryable = [
                            item for item in bad if item.upload_id in project.pending_uploads
                        ]
                        if retryable and st.button(
                            "Повторить отправку сохранённых файлов",
                            key=f"retry_saved_uploads_{message.id}",
                        ):
                            for item in retryable:
                                name, content, media_type = project.pending_uploads[item.upload_id]
                                retry_message_upload(
                                    project,
                                    api,
                                    message.id,
                                    item.upload_id,
                                    name,
                                    content,
                                    media_type,
                                )
                                refreshed_message = next(
                                    (
                                        current
                                        for current in project.messages
                                        if current.id == message.id
                                    ),
                                    None,
                                )
                                if refreshed_message and any(
                                    current.upload_id == item.upload_id
                                    and current.status == "uploaded"
                                    for attachment in refreshed_message.attachments
                                    for current in attachment.items
                                ):
                                    project.pending_uploads.pop(item.upload_id, None)
                            st.rerun()
                        if st.button("Проверить загруженные", key=f"reconcile_{message.id}"):
                            check_message_uploads(project, api, message.id)
                            st.rerun()
                    if (bad or awaiting_files) and not project.archived:
                        selected_files = st.file_uploader(
                            "Добавить недостающие файлы",
                            type=["pdf", "docx", "xlsx", "zip"],
                            accept_multiple_files=True,
                            key=f"add_message_files_{message.id}",
                        )
                        if selected_files and st.button(
                            "Добавить недостающие файлы",
                            key=f"add_message_files_submit_{message.id}",
                        ):
                            complete = add_files_to_message(
                                project,
                                api,
                                message.id,
                                [
                                    (f.name, f.getvalue(), f.type or "application/octet-stream")
                                    for f in selected_files
                                ],
                            )
                            emit_upload_notice(
                                not complete,
                                "Файлы загружены." if complete else "Не все файлы подтверждены.",
                            )
                            st.rerun()
                    for attachment in message.attachments if not project.archived else []:
                        for item in attachment.items:
                            if item.status not in {"unknown", "rejected"}:
                                continue
                            if attachment.kind == "zip" and item.filename == attachment.filename:
                                selected_file = st.file_uploader(
                                    f"Выберите исправленный ZIP: {attachment.filename}",
                                    type=["zip"],
                                    key=f"retry_zip_{attachment.attachment_id}",
                                )
                                if selected_file and st.button(
                                    "Заменить повреждённый архив",
                                    key=f"replace_zip_{attachment.attachment_id}",
                                ):
                                    complete = replace_rejected_zip(
                                        project,
                                        api,
                                        message.id,
                                        attachment.attachment_id,
                                        attachment.filename,
                                        selected_file.getvalue(),
                                    )
                                    emit_upload_notice(
                                        not complete,
                                        "Файлы загружены."
                                        if complete
                                        else "Не все файлы подтверждены.",
                                    )
                                    st.rerun()
                                continue
                            selected_file = st.file_uploader(
                                f"Выберите файл заново: {item.filename}",
                                type=["pdf", "docx", "xlsx"],
                                key=f"retry_file_{item.upload_id}",
                            )
                            if selected_file and st.button(
                                "Повторить загрузку", key=f"retry_{item.upload_id}"
                            ):
                                complete = retry_message_upload(
                                    project,
                                    api,
                                    message.id,
                                    item.upload_id,
                                    item.filename,
                                    selected_file.getvalue(),
                                    selected_file.type or "application/octet-stream",
                                )
                                emit_upload_notice(
                                    not complete,
                                    "Файлы загружены."
                                    if complete
                                    else "Не все файлы подтверждены.",
                                )
                                st.rerun()


# Вид запроса система определяет по тексту.
QUICK_REQUESTS = [
    ("Проверить документы", "Проверь все загруженные документы", True),
    ("Проверить и исправить", "Проверь документы и исправь найденные нарушения", True),
    ("Что умеет система", "Что ты умеешь и какие документы можно проверить?", False),
]
ASSISTANT_AVATAR = ":material/auto_awesome:"


def render_files(documents: list[Document]) -> None:
    """Протокол проверки и исправленные документы запуска: кнопки скачивания."""
    with st.container(horizontal=True, key=f"files_{documents[0].run_id}", wrap=True):
        for document in documents:
            label = "Протокол" if document.kind == "check_protocol" else "Исправленный документ"
            st.download_button(
                f"{label}: {short_filename(document.filename)}",
                data=partial(api.download, project.session_id, document.id),
                file_name=document.filename,
                mime=document.content_type,
                icon=":material/description:",
                key=f"output_{project.session_id}_{document.id}",
                on_click="ignore",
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
                    disabled=project.archived or (needs_documents and not project.documents),
                    help="Сначала прикрепите документы" if needs_documents else None,
                ):
                    send(message)
                    st.rerun()


def render_question(question: Question) -> None:
    edits = question.edits or []
    can_select = question.type == "confirmation" and len(edits) > 1
    selected: list[str] = []
    if can_select:
        explanation, separator, _ = question.question.partition("\n\nПредлагаемое изменение:\n")
        if separator:
            st.markdown(explanation)
        with st.expander("Полный черновик правок"):
            st.markdown(question.question)
        st.markdown("Отметьте правки, которые нужно применить.")
        for number, edit in enumerate(edits, start=1):
            if st.checkbox(f"{number}\\. {edit}", key=f"edit_{question.question_id}_{number}"):
                selected.append(str(number))
        st.caption(f"Выбрано {len(selected)} из {len(edits)}")
    else:
        st.markdown(question.question)

    if can_select or question.options:
        with st.container(horizontal=True, key=f"options_{question.question_id}", wrap=True):
            if can_select and st.button(
                "Применить выбранные",
                key=f"apply_selected_{question.question_id}",
                type="primary",
                disabled=not selected,
            ):
                answer_question(project, api, f"Применить выбранные: {', '.join(selected)}")
                st.rerun()
            for index, option in enumerate(question.options):
                label = "Применить все" if can_select and option == "Применить" else option
                kind = (
                    "primary"
                    if not can_select and index == 0 and question.type == "confirmation"
                    else "secondary"
                )
                if st.button(label, key=f"option_{question.question_id}_{index}", type=kind):
                    answer_question(project, api, option)
                    st.rerun()
        st.caption("Или напишите свой ответ в поле ввода.")


def render_cancel_button(run_id: str) -> None:
    if st.button(
        "Остановить", icon=":material/stop_circle:", type="tertiary", key=f"cancel_{run_id}"
    ):
        cancel_run(project, api)
        st.rerun()


@st.fragment(run_every=0.4, key="run_progress")
def render_progress() -> None:
    run = project.run
    if (
        st.session_state.selected_session != project.session_id
        or run is None
        or run.status not in BUSY
    ):
        return
    stage = None
    reader = st.session_state.run_progress
    if reader is not None:
        if reader.key != (project.session_id, run.run_id):
            return
        if reader.closed:
            st.rerun()  # Returning to a tab after the reader's idle timeout.
        stage, terminal = reader.poll()
        if terminal:
            reader.close()
            # The workspace may already show a later resume of the same run.
            st.session_state.finished_progress = (reader.key, reader.version)
            load_conversation(project, api)
            st.rerun()
    if run.cancel_requested_at is not None:
        st.caption("Отменяем…")
    elif stage is None or (run.status == RunStatus.QUEUED and stage.stage == "queued"):
        st.caption(f"{STATUS_LABELS[run.status]}…")
    else:
        st.caption(stage.label)
        if stage.current is not None and stage.total and stage.current <= stage.total:
            st.progress(stage.current / stage.total, width=240)


def render_active_run(last_visible_date: date | None) -> None:
    run = project.run
    if run is None:
        return
    if run.status in BUSY or run.status == RunStatus.WAITING_FOR_INPUT:
        question = run.question if run.status == RunStatus.WAITING_FOR_INPUT else None
        question_time = (run.updated_at or run.created_at) if question is not None else None
        local_question_time = _local_time(question_time) if question_time is not None else None
        if local_question_time is not None:
            _show_date(local_question_time, last_visible_date)
        cancelling = run.status == RunStatus.RUNNING and run.cancel_requested_at is not None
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
                if run.status in BUSY:
                    render_progress()
                else:
                    st.caption(f"{STATUS_LABELS[run.status]}…")
            if not cancelling:
                render_cancel_button(run.run_id)
    elif run.status == RunStatus.FAILED:
        st.error(run.error_message or "Запрос завершился с ошибкой. Попробуйте ещё раз.")
    elif run.status == RunStatus.CANCELLED:
        st.caption("Запрос остановлен.")
    elif run.status == RunStatus.COMPLETED:
        st.caption("Запрос завершён.")


# Keep the scrollport collapsed until layout.css gives it the available height.
chat_viewport = st.container(
    key=f"chat_viewport_{project.session_id}", height=1, border=False, autoscroll=False
)
conversation = chat_viewport.container(key="conversation")
with conversation:
    timezone = _browser_timezone()
    timeline = [(_aware(m.created_at), 0, m) for m in project.messages]
    timeline.sort(key=lambda item: (item[0], item[1]))
    last_assistant_message_ids = {m.run_id: m.id for m in project.messages if m.role == "assistant"}
    run = project.run
    current = run.run_id if run else None
    pending_question = run.question if run and run.status == RunStatus.WAITING_FOR_INPUT else None
    question_rendered = False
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
        if entry.role == "user":
            render_user_message(entry, local_moment)
            if (
                entry.run_id is not None
                and entry.run_id not in last_assistant_message_ids
                and unanswered.get(entry.run_id) == entry.id
            ):
                st.caption("Ответа нет: запрос не выполнен или остановлен.")
            continue
        with st.chat_message("assistant", avatar=ASSISTANT_AVATAR):
            is_pending_question = (
                pending_question is not None
                and entry.run_id == current
                and entry.id == last_assistant_message_ids[current]
                and entry.content == pending_question.question
            )
            if is_pending_question:
                render_question(pending_question)
                question_rendered = True
            else:
                st.markdown(entry.content)
            st.caption(local_moment.strftime("%H:%M"))
            if is_pending_question:
                render_cancel_button(current)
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
    if not question_rendered:
        render_active_run(previous_date)
    if project.notices:
        for level, message in project.notices:
            getattr(st, level)(message)
    for message_id, pending in list(project.pending_messages.items()):
        if st.button(
            "Повторить отправку", key=f"retry_message_{message_id}", disabled=project.active
        ):
            complete = retry_pending_message(project, api, message_id)
            if pending["attachments"]:
                emit_upload_notice(
                    not complete,
                    "Файлы загружены." if complete else "Не все файлы подтверждены.",
                )
            st.rerun()
    for message_id in sorted(project.pending_runs.difference(m.id for m in project.messages)):
        render_saved_message_start(message_id, "Проверить запуск")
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
with st.bottom:
    with st.container(key="message_composer", gap=None):
        # Keep visited pickers mounted so Streamlit retains pending and completed uploads.
        picker_sessions = st.session_state.setdefault("draft_picker_sessions", {})
        picker_sessions[project.session_id] = None
        for session_id in list(picker_sessions):
            item = projects.get(session_id)
            if item is None:
                del picker_sessions[session_id]
                continue
            picker_key = f"composer_files_{session_id}_{item.draft_picker_epoch}"
            with st.container(key=f"draft_picker_{session_id}", gap=None):
                st.file_uploader(
                    "Прикрепить документы",
                    type=["pdf", "docx", "xlsx", "zip"],
                    accept_multiple_files=True,
                    key=picker_key,
                    disabled=item.active or item.archived,
                    label_visibility="collapsed",
                    on_change=_save_composer_files,
                    args=(session_id, picker_key),
                )
                if session_id == project.session_id:
                    st.html('<span class="active-draft-picker" hidden></span>')

        chat_key = f"attachments_{project.session_id}_{project.upload_epoch}"
        if st.session_state.get("visible_composer") != chat_key:
            st.session_state.visible_composer = chat_key
            if project.draft_text:
                st.session_state[chat_key] = project.draft_text
        submission = st.chat_input(
            placeholder,
            key=chat_key,
            # Streamlit includes accept_file in the widget ID. Keep the textarea
            # mounted when a remote run changes the composer mode during typing.
            accept_file="multiple",
            file_type=["pdf", "docx", "xlsx", "zip"],
            disabled=busy or project.archived,
        )
        with st.container(key="draft_send", gap=None):
            files_submitted = st.button(
                "Отправить", key=f"send_{project.session_id}", disabled=busy or project.archived
            )
        bridge_key = f"draft_bridge_{project.session_id}_{project.upload_epoch}"
        DRAFT_COMPOSER(
            key=bridge_key,
            data={
                "text": project.draft_text,
                "attachmentsAllowed": not waiting,
                "filesOnlyAllowed": bool(project.draft_files)
                and not (waiting or busy or project.archived),
            },
            on_text_change=lambda: _remember_composer_text(project.session_id, bridge_key),
        )

    if submission is not None or files_submitted:
        st.session_state.pop("visible_composer", None)
        raw_text = project.draft_text
        if submission is not None:
            raw_text = submission if isinstance(submission, str) else submission.text
        _save_composer_text(project, raw_text)
        text = raw_text.strip()
        files = list(project.draft_files)
        if submission is not None and not isinstance(submission, str):
            for file in submission.files:
                attached = (file.name, file.getvalue(), file.type or "application/octet-stream")
                if attached not in files:
                    files.append(attached)
            project.draft_files = files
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
            st.rerun()
        if waiting:
            if text:
                answer_question(project, api, text)
            else:
                project.notices = [("warning", "Введите ответ на вопрос.")]
        else:
            submit_message(project, api, raw_text, files)
            if files:
                partial = project.last_submission_outcome is not True
                emit_upload_notice(
                    partial,
                    ("Не все файлы подтверждены." if partial else "Файлы загружены."),
                )
            sync_url(project)
            if project.draft_message_saved:
                project.clear_draft()
        st.rerun()

# Handle any explicit submit before a refresh delivered in the same rerun.
with conversation:
    synchronize_workspace()
