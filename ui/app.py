"""Streamlit prototype for project-based document analysis dialogs."""

from collections.abc import Sequence
from typing import Protocol, cast
from uuid import uuid4

import streamlit as st
import streamlit.components.v1 as components

if __package__:
    from .mock_backend import (
        SCENARIO_LABELS,
        DemoScenario,
        create_project,
        initial_projects,
        respond,
        user_message,
    )
    from .models import (
        ChatMessage,
        DocumentMetadata,
        MessageKind,
        MessageRole,
        Project,
        RunStatus,
    )
else:
    from mock_backend import (
        SCENARIO_LABELS,
        DemoScenario,
        create_project,
        initial_projects,
        respond,
        user_message,
    )
    from models import (
        ChatMessage,
        DocumentMetadata,
        MessageKind,
        MessageRole,
        Project,
        RunStatus,
    )

st.set_page_config(page_title="edu-doc-agent", page_icon="📚", layout="wide")

STATUS_LABELS: dict[RunStatus, str] = {
    RunStatus.IDLE: "Готов к работе",
    RunStatus.QUEUED: "В очереди",
    RunStatus.RUNNING: "Выполняется",
    RunStatus.WAITING_FOR_INPUT: "Ожидает уточнения",
    RunStatus.COMPLETED: "Последняя операция завершена",
    RunStatus.FAILED: "Ошибка",
    RunStatus.CANCELLED: "Отменено",
}

CHAT_HISTORY_HEIGHT = 520


class UploadedFileLike(Protocol):
    """Subset of UploadedFile used by the metadata-only prototype."""

    name: str
    size: int
    type: str | None


class ChatSubmission(Protocol):
    """Text and files returned by a file-enabled chat input."""

    text: str
    files: list[UploadedFileLike]


def _projects() -> list[Project]:
    if "projects" not in st.session_state:
        st.session_state.projects = initial_projects()
        st.session_state.selected_project_id = st.session_state.projects[0].id
    return st.session_state.projects


def _selected_project() -> Project:
    projects = _projects()
    selected_id = st.session_state.selected_project_id
    return next((project for project in projects if project.id == selected_id), projects[0])


def _render_sidebar() -> None:
    projects = _projects()
    with st.sidebar:
        st.title("Проекты")
        for project in projects:
            is_selected = project.id == st.session_state.selected_project_id
            if st.button(
                project.name,
                key=f"select_project_{project.id}",
                type="primary" if is_selected else "secondary",
                use_container_width=True,
            ):
                st.session_state.selected_project_id = project.id
                st.rerun()

        with st.expander("＋ Новый проект"):
            with st.form("create-project", clear_on_submit=True):
                name = st.text_input("Название ОП", placeholder="Например, Математика — 2026")
                description = st.text_area("Описание", height=80)
                submitted = st.form_submit_button(
                    "Создать", type="primary", use_container_width=True
                )
            if submitted:
                if name.strip():
                    project = create_project(name, description)
                    projects.append(project)
                    st.session_state.selected_project_id = project.id
                    st.rerun()
                else:
                    st.warning("Введите название проекта.")

        st.divider()
        st.caption("Демонстрационный режим · данные хранятся только в текущей сессии")


def _render_report(message: ChatMessage) -> None:
    st.markdown(f"**{message.content}**")
    verdict = message.payload.get("verdict", "Нет данных")
    complete = message.payload.get("is_complete", False)
    left, right = st.columns(2)
    left.metric("Итог", verdict)
    right.metric("Полнота", "Полная" if complete else "Неполная")
    for finding in message.payload.get("findings", []):
        with st.container(border=True):
            st.markdown(f"**{finding['severity']} · {finding['title']}**")
            st.caption(f"Источник: {finding['source']}")
    st.caption("Демонстрационные данные — результат реальной проверки не выполнялся.")


def _render_message(project: Project, message: ChatMessage) -> None:
    avatar = "🧑‍💻" if message.role is MessageRole.USER else "📚"
    chat_role = "user" if message.role is MessageRole.USER else "assistant"
    with st.chat_message(chat_role, avatar=avatar):
        if message.kind is MessageKind.REPORT:
            _render_report(message)
        else:
            if message.content:
                st.markdown(message.content)
            if message.kind is MessageKind.CLARIFICATION:
                st.info("Система ожидает ответ или недостающий документ.", icon="ℹ️")
        if message.document_ids:
            documents_by_id = {document.id: document for document in project.documents}
            names = [
                documents_by_id[document_id].name
                for document_id in message.document_ids
                if document_id in documents_by_id
            ]
            if names:
                st.caption(f"📎 Вложения: {', '.join(names)}")


def _register_documents(
    project: Project, uploaded_files: Sequence[UploadedFileLike]
) -> tuple[str, ...]:
    document_ids: list[str] = []
    for uploaded_file in uploaded_files:
        document = DocumentMetadata(
            id=str(uuid4()),
            name=uploaded_file.name,
            media_type=uploaded_file.type or "application/octet-stream",
            size=uploaded_file.size,
        )
        project.documents.append(document)
        document_ids.append(document.id)
    return tuple(document_ids)


def _submit(
    project: Project,
    prompt: str,
    scenario: DemoScenario | None = None,
    uploaded_files: Sequence[UploadedFileLike] = (),
) -> None:
    document_ids = _register_documents(project, uploaded_files)
    project.messages.append(user_message(prompt, document_ids))
    project.run_status = RunStatus.RUNNING
    project.messages.append(respond(project, scenario))


def _render_documents(project: Project) -> None:
    with st.expander(f"Документы проекта · {len(project.documents)}", expanded=False):
        if not project.documents:
            st.caption("Документы пока не добавлены.")
            return
        for document in project.documents:
            size_kib = document.size / 1024
            st.write(f"📄 {document.name} · {size_kib:.1f} КиБ")


def _render_workspace(project: Project) -> None:
    st.title(project.name)
    if project.description:
        st.caption(project.description)

    status_column, documents_column = st.columns([2, 1])
    status_column.markdown(f"**Статус:** {STATUS_LABELS[project.run_status]}")
    with documents_column:
        _render_documents(project)

    st.subheader("Диалог")
    components.html(
        """
        <script>
        (() => {
            const parentWindow = window.parent;
            const prototype = parentWindow.Element.prototype;
            const marker = "__eduDocAgentOriginalScrollTop";
            if (prototype[marker]) return;

            const originalScrollTop = Object.getOwnPropertyDescriptor(
                prototype, "scrollTop"
            );
            Object.defineProperty(prototype, marker, { value: originalScrollTop });
            Object.defineProperty(prototype, "scrollTop", {
                configurable: originalScrollTop.configurable,
                enumerable: originalScrollTop.enumerable,
                get: originalScrollTop.get,
                set(value) {
                    const isChatHistory = Array.from(this.classList ?? []).some(
                        (name) => name.startsWith("st-key-chat_history_")
                    );
                    const maximum = this.scrollHeight - this.clientHeight;
                    if (isChatHistory && value > this.scrollTop && maximum > 0) {
                        originalScrollTop.set.call(this, maximum);
                        return;
                    }
                    originalScrollTop.set.call(this, value);
                },
            });

            const initializeChatHistory = () => {
                const histories = parentWindow.document.querySelectorAll(
                    '[class*="st-key-chat_history_"]'
                );
                histories.forEach((history) => {
                    const maximum = history.scrollHeight - history.clientHeight;
                    if (!history.dataset.instantScrollInitialized && maximum > 0) {
                        originalScrollTop.set.call(history, maximum);
                        history.dataset.instantScrollInitialized = "true";
                    }
                });
            };
            const observer = new parentWindow.MutationObserver(initializeChatHistory);
            observer.observe(parentWindow.document.body, {
                childList: true,
                subtree: true,
            });
            initializeChatHistory();
        })();
        </script>
        """,
        height=0,
    )
    with st.container(
        border=True,
        key=f"chat_history_{project.id}",
        height=CHAT_HISTORY_HEIGHT,
        autoscroll=True,
    ):
        if project.messages:
            for message in project.messages:
                _render_message(project, message)
        else:
            st.caption("История диалога пока пуста.")

    st.subheader("Демонстрационные сценарии")
    scenario_columns = st.columns(len(SCENARIO_LABELS))
    for column, (scenario, label) in zip(scenario_columns, SCENARIO_LABELS.items(), strict=True):
        if column.button(label, key=f"scenario-{project.id}-{scenario}", use_container_width=True):
            _submit(project, label, scenario)
            st.rerun()

    submission = cast(
        ChatSubmission | None,
        st.chat_input(
            "Введите сообщение или прикрепите документы",
            key=f"chat_input_{project.id}",
            accept_file="multiple",
            file_type=["pdf", "docx", "xlsx"],
        ),
    )
    if submission:
        _submit(project, submission.text, uploaded_files=submission.files)
        st.rerun()


_render_sidebar()
_render_workspace(_selected_project())
