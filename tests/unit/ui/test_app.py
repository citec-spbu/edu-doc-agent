from pathlib import Path

import httpx
from streamlit.testing.v1 import AppTest

from .test_api_client import DOC, RUN

APP_FILE = Path(__file__).parents[3] / "ui" / "app.py"


def button(app, label):
    return next(item for item in app.button if item.label == label)


def text_input(app, label):
    return next(item for item in app.text_input if item.label == label)


def app_with_project():
    """Existing-workspace scenarios start by explicitly creating a project."""
    app = AppTest.from_file(APP_FILE).run()
    if "projects" in app.session_state and not app.session_state["projects"]:
        text_input(app, "Название ОП").set_value("Тестовый проект")
        button(app, "Создать").click().run()
    return app


def test_start_poll_and_rerun_never_posts_again(http):
    handler, requests = http
    status = "running"

    def respond(request):
        if request.method == "POST":
            return httpx.Response(202, json=RUN)
        if "/runs/" in request.url.path:
            return httpx.Response(200, json={**RUN, "status": status})
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = app_with_project()
    button(app, "Запустить обработчик").click().run()
    assert not app.exception
    assert button(app, "Запустить обработчик").disabled
    assert app.query_params["run_id"] == "run-1"
    status = "completed"
    app.run()
    app.run()
    assert not app.exception
    assert not button(app, "Запустить обработчик").disabled
    assert sum(request.method == "POST" for request in requests) == 1
    assert len(app.chat_message) == 0 and len(app.chat_input) == 1
    assert any("не проверяется" in caption.value for caption in app.caption)
    get_count = len(requests)
    app.run()
    assert len(requests) == get_count  # terminal run no longer polled


def test_url_restore_and_workspace_switch(http):
    handler, requests = http

    def respond(request):
        if "/runs/" in request.url.path:
            return httpx.Response(200, json={**RUN, "status": "waiting_for_input"})
        return httpx.Response(200, json={"items": [DOC] if "/session/" in request.url.path else []})

    handler.side_effect = respond
    app = AppTest.from_file(APP_FILE)
    app.query_params.update(session_id="session", run_id="run-1")
    app.run()
    assert not app.exception
    assert app.session_state["projects"]["session"].documents[0].id == "doc-1"
    button(app, "Прикреплённые документы").click().run()
    assert button(app, "Удалить").disabled
    text_input(app, "Известный session_id").set_value("other")
    button(app, "Открыть сессию").click().run()
    assert not app.exception
    assert app.session_state["selected_session"] == "other"
    assert "run_id" not in app.query_params
    assert app.session_state["projects"]["other"].documents == []
    button(app, "Проект session").click().run()
    assert app.query_params["run_id"] == "run-1"
    assert all(request.method == "GET" for request in requests)


def test_failed_process_and_open_known_run(http):
    handler, requests = http

    def respond(request):
        if request.method == "POST":
            return httpx.Response(409)
        if "/runs/" in request.url.path:
            return httpx.Response(200, json={**RUN, "status": "completed"})
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = app_with_project()
    button(app, "Запустить обработчик").click().run()
    app.run()
    assert "run_id" not in app.query_params
    assert any("неизвестен" in warning.value for warning in app.warning)
    text_input(app, "Известный run_id").set_value("run-1")
    button(app, "Открыть запуск").click().run()
    assert not app.exception
    assert app.query_params["run_id"] == "run-1"
    assert sum(request.method == "POST" for request in requests) == 1


def test_download_and_hidden_deletion_can_be_retried(http):
    handler, requests = http
    deleted = False
    delete_count = 0

    def respond(request):
        nonlocal deleted, delete_count
        if request.method == "DELETE":
            delete_count += 1
            deleted = True
            return httpx.Response(500 if delete_count == 1 else 204)
        if request.url.path.endswith("/doc-1"):
            return httpx.Response(200, content=b"%PDF-synthetic\x00")
        return httpx.Response(200, json={"items": [] if deleted else [DOC]})

    handler.side_effect = respond
    app = app_with_project()
    session_id = app.session_state["selected_session"]
    button(app, "Прикреплённые документы").click().run()
    project = app.session_state["projects"][session_id]
    assert project.downloads["doc-1"] == b"%PDF-synthetic\x00"
    assert app.get("download_button")[0].proto.label == "Скачать"
    button(app, "Удалить").click().run()
    assert not app.exception
    assert project.documents == []
    assert "doc-1" in project.pending_deletes
    app.run()
    assert delete_count == 1
    button(app, "Повторить удаление").click().run()
    assert not app.exception
    assert delete_count == 2 and project.pending_deletes == {}
    assert not project.downloads


def test_poll_error_keeps_running_state_and_no_extra_process(http):
    handler, requests = http
    fail = False

    def respond(request):
        if "/runs/" in request.url.path:
            if fail:
                raise httpx.ConnectError("private URL")
            return httpx.Response(200, json={**RUN, "status": "running"})
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = AppTest.from_file(APP_FILE)
    app.query_params.update(session_id="session", run_id="run-1")
    app.run()
    fail = True
    app.run()
    assert not app.exception
    assert button(app, "Запустить обработчик").disabled
    assert app.session_state["projects"]["session"].run.status == "running"
    assert any("последнее известное" in error.value for error in app.error)
    assert not any("private" in error.value for error in app.error)
    assert all(request.method == "GET" for request in requests)


def test_chat_attachments_submit_bytes_once_and_keep_partial_success(http, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    import streamlit as st

    handler, requests = http
    uploaded = []
    submissions = []

    def chat_input(*args, **kwargs):
        return submissions.pop(0) if submissions else None

    monkeypatch.setattr(st, "chat_input", chat_input)

    def respond(request):
        if request.method == "POST":
            uploaded.append(request.content)
            if len(uploaded) == 2:
                return httpx.Response(413)
            return httpx.Response(201, json=DOC)
        return httpx.Response(200, json={"items": [DOC] if uploaded else []})

    handler.side_effect = respond
    app = app_with_project()
    assert not uploaded
    submissions.append(
        SimpleNamespace(
            text="Проверь документы",
            files=[
                SimpleNamespace(
                    name="a.pdf", type="application/pdf", getvalue=BytesIO(b"%PDF-a").getvalue
                ),
                SimpleNamespace(
                    name="b.pdf", type="application/pdf", getvalue=BytesIO(b"%PDF-b").getvalue
                ),
            ],
        )
    )
    app.run()
    assert not app.exception
    assert len(uploaded) == 2
    assert b"%PDF-a" in uploaded[0] and b"%PDF-b" in uploaded[1]
    assert any("Загружен" in notice.value for notice in app.success)
    assert any("мог сохраниться" in notice.value for notice in app.error)
    assert any("Текст не отправлен" in notice.value for notice in app.warning)
    app.run()
    assert len(uploaded) == 2
    assert not any(request.url.path.endswith("/process") for request in requests)


def test_workspaces_survive_new_streamlit_session_and_root_url(http, browser_index):
    app = app_with_project()
    first_id = app.session_state["selected_session"]
    text_input(app, "Название ОП").set_value("Сохранённая область")
    app.text_area[0].set_value("Сохранённое описание")
    button(app, "Создать").click().run()
    second_id = app.session_state["selected_session"]
    assert second_id != first_id
    saved = next(iter(browser_index.values()))
    assert "Сохранённая область" in saved
    # Fresh Streamlit state, no URL IDs, same browser storage (also models a server restart).
    refreshed = app_with_project()
    assert not refreshed.exception
    assert refreshed.session_state["selected_session"] == second_id
    assert len(refreshed.session_state["projects"]) == 2
    project = refreshed.session_state["projects"][second_id]
    assert project.name == "Сохранённая область" and project.description == "Сохранённое описание"
    assert refreshed.query_params["session_id"] == second_id
    button(refreshed, "Тестовый проект").click().run()
    again = app_with_project()
    assert again.session_state["selected_session"] == first_id


def test_saved_run_is_read_again_after_reload_without_process(http, browser_index):
    handler, requests = http

    def respond(request):
        if "/runs/" in request.url.path:
            return httpx.Response(200, json={**RUN, "status": "completed"})
        return httpx.Response(200, json={"items": [DOC]})

    handler.side_effect = respond
    app = app_with_project()
    text_input(app, "Известный run_id").set_value("run-1")
    button(app, "Открыть запуск").click().run()
    restored = app_with_project()
    assert not restored.exception
    project = restored.session_state["projects"][restored.session_state["selected_session"]]
    assert project.run_id == "run-1" and project.run.status == "completed"
    assert project.documents[0].id == "doc-1"
    assert all(request.method == "GET" for request in requests)


def test_browser_restore_finishes_before_http_or_default_save(http, monkeypatch):
    import browser_storage

    handler, requests = http
    calls = []

    def bridge(*, data, **kwargs):
        calls.append(data)
        return {"loaded": None}

    monkeypatch.setattr(browser_storage, "_bridge", bridge)
    app = app_with_project()
    assert not app.exception and not requests
    assert "projects" not in app.session_state
    assert all(call["snapshot"] is None for call in calls)


def test_corrupt_browser_index_is_not_overwritten(http, browser_index):
    app_with_project()
    key = next(iter(browser_index))
    browser_index[key] = "damaged original data"
    restored = app_with_project()
    assert not restored.exception
    assert browser_index[key] == "damaged original data"
    assert any("могут потеряться" in warning.value for warning in restored.warning)


def test_unavailable_browser_storage_has_explicit_warning(http, monkeypatch):
    import browser_storage

    monkeypatch.setattr(
        browser_storage,
        "_bridge",
        lambda **kwargs: {
            "loaded": {"raw": None, "error": True},
            "storage_error": True,
        },
    )
    app = app_with_project()
    assert not app.exception
    assert any("могут потеряться" in warning.value for warning in app.warning)


def test_draft_layout_has_sidebar_projects_chat_plus_and_collapsed_details(http):
    app = app_with_project()
    assert not app.exception
    assert any(item.value == "Проекты" for item in app.sidebar.title)
    assert app.sidebar.button[0].proto.type == "tertiary"
    new_project = next(item for item in app.sidebar.expander if item.label == "＋ Новый проект")
    assert [item.label for item in new_project.text_input] == ["Название ОП"]
    assert not new_project.proto.expanded
    details = next(item for item in app.expander if item.label == "Технические детали")
    assert not details.proto.expanded
    assert {item.label for item in details.text_input} == {
        "Известный session_id",
        "Известный run_id",
        "Известный doc_id для повторной очистки",
    }
    chat = app.chat_input[0]
    assert chat.proto.accept_file == 2
    assert list(chat.proto.file_type) == [".pdf", ".docx", ".xlsx"]
    assert not app.get("file_uploader")
    assert not any("Демонстрационные" in item.value for item in app.subheader)


def test_text_only_is_not_sent_and_creates_no_server_dialog(http):
    handler, requests = http
    app = app_with_project()
    before = len(requests)
    app.chat_input[0].set_value("Проверь документы").run()
    assert not app.exception
    assert len(requests) == before
    assert len(app.chat_message) == 1
    assert app.chat_message[0].name == "user"
    assert any("Текст не отправлен" in notice.value for notice in app.warning)


def test_new_project_requires_name_and_keeps_existing_workspaces(http):
    app = app_with_project()
    first = app.session_state["selected_session"]
    text_input(app, "Название ОП").set_value("   ")
    button(app, "Создать").click().run()
    assert len(app.session_state["projects"]) == 1
    assert app.session_state["selected_session"] == first
    assert any("Введите название" in warning.value for warning in app.warning)


def test_attachment_panel_is_collapsed_and_icons_download_prepared_bytes_once(http):
    handler, requests = http
    documents = [
        {**DOC, "id": f"doc-{index}", "filename": f"synthetic-{index}.pdf"} for index in range(3)
    ]

    def respond(request):
        if request.url.path.endswith("/documents"):
            return httpx.Response(200, json={"items": documents})
        return httpx.Response(200, content=b"synthetic binary file")

    handler.side_effect = respond
    app = app_with_project()
    assert not app.session_state["attachments_open"]
    assert not app.get("download_button")
    assert len(requests) == 1  # Closed panel does not fetch file bytes.
    button(app, "Прикреплённые документы").click().run()
    assert app.session_state["attachments_open"]
    assert len(app.get("download_button")) == 3
    assert len(requests) == 4
    assert all(not item.proto.disabled for item in app.get("download_button"))
    assert any(item.value == "#### Прикреплённые документы" for item in app.markdown)
    assert not any(item.label == "Подготовить скачивание" for item in app.button)
    app.run()
    assert len(requests) == 4  # Cached immutable bytes survive reruns.
    button(app, "Закрыть прикреплённые документы").click().run()
    assert not app.get("download_button") and len(app.chat_input) == 1
    button(app, "Прикреплённые документы").click().run()
    assert len(app.get("download_button")) == 3 and len(requests) == 4


def test_unavailable_file_has_disabled_download_and_safe_error(http):
    handler, requests = http

    def respond(request):
        if request.url.path.endswith("/documents"):
            return httpx.Response(200, json={"items": [DOC]})
        return httpx.Response(500, text="private internal details")

    handler.side_effect = respond
    app = app_with_project()
    button(app, "Прикреплённые документы").click().run()
    assert not app.exception
    assert app.get("download_button")[0].proto.disabled
    assert any("Скачивание недоступно" in caption.value for caption in app.caption)
    assert not any("private" in caption.value for caption in app.caption)


def test_local_input_history_is_ordered_and_isolated_by_project(http):
    app = app_with_project()
    app.chat_input[0].set_value("Первый ввод").run()
    app.chat_input[0].set_value("Второй ввод").run()
    assert [message.markdown[0].value for message in app.chat_message] == [
        "Первый ввод",
        "Второй ввод",
    ]
    assert all(message.name == "user" for message in app.chat_message)
    text_input(app, "Название ОП").set_value("Другой проект")
    button(app, "Создать").click().run()
    assert not app.chat_message
    button(app, "Тестовый проект").click().run()
    assert len(app.chat_message) == 2


def test_more_menu_opens_documents_and_upload_hint_stays_in_panel(http):
    app = app_with_project()
    assert app.get("popover")[0].proto.popover.label == "Ещё"
    assert app.chat_input[0].placeholder == "Сообщение"
    assert not any("через ＋" in caption.value for caption in app.caption)
    assert button(app, "Прикреплённые документы").proto.type == "tertiary"
    button(app, "Прикреплённые документы").click().run()
    assert app.session_state["attachments_open"]
    assert not app.get("popover")
    assert any("через ＋" in caption.value for caption in app.caption)
    assert any(item.value == "#### Прикреплённые документы" for item in app.markdown)
    assert button(app, "Обновить список").key != button(app, "Закрыть прикреплённые документы").key
    button(app, "Закрыть прикреплённые документы").click().run()
    assert app.get("popover") and not app.session_state["attachments_open"]


def test_edit_project_retains_identity_and_documents_and_survives_reload(http, browser_index):
    from ui.models import Document

    handler, requests = http
    app = app_with_project()
    first_id = app.session_state["selected_session"]
    text_input(app, "Название ОП").set_value("Второй проект")
    button(app, "Создать").click().run()
    selected = app.session_state["selected_session"]
    project = app.session_state["projects"][selected]
    project.documents = [Document(**{**DOC, "session_id": selected})]
    project.pending_deletes = {"pending-document": "synthetic.pdf"}
    request_count = len(requests)
    next(item for item in app.button if item.key == f"edit_{selected}").click().run()
    text_input(app, "Название проекта").set_value("  Обновлённое название  ")
    next(item for item in app.text_area if item.label == "Описание проекта").set_value(
        "  Описание  "
    )
    button(app, "Сохранить").click().run()
    assert not app.exception
    assert app.session_state["selected_session"] == selected
    assert project.session_id == selected and project.name == "Обновлённое название"
    assert project.description == "Описание"
    assert project.documents[0].id == DOC["id"]
    assert project.pending_deletes == {"pending-document": "synthetic.pdf"}
    assert app.session_state["projects"][first_id].name == "Тестовый проект"
    assert len(requests) == request_count  # No invented server metadata endpoint.
    restored = app_with_project()
    assert not restored.exception
    assert restored.session_state["selected_session"] == selected
    assert restored.session_state["projects"][selected].name == "Обновлённое название"
    assert restored.session_state["projects"][selected].description == "Описание"


def test_edit_project_rejects_blank_name_without_changing_saved_data(http, browser_index):
    app = app_with_project()
    sid = app.session_state["selected_session"]
    original = next(iter(browser_index.values()))
    next(item for item in app.button if item.key == f"edit_{sid}").click().run()
    text_input(app, "Название проекта").set_value("   ")
    next(item for item in app.text_area if item.label == "Описание проекта").set_value(
        "Не сохранять"
    )
    button(app, "Сохранить").click().run()
    assert app.session_state["projects"][sid].name == "Тестовый проект"
    assert app.session_state["projects"][sid].description == ""
    assert next(iter(browser_index.values())) == original
    assert any("Введите название проекта" in warning.value for warning in app.warning)


def test_empty_browser_has_no_automatic_project_or_http_requests(http, browser_index):
    handler, requests = http
    app = AppTest.from_file(APP_FILE).run()
    assert not app.exception
    assert app.session_state["projects"] == {}
    assert app.session_state["selected_session"] is None
    assert "session_id" not in app.query_params
    assert not requests
    assert app.chat_input[0].proto.disabled
    assert any(item.value == "Создайте первый проект" for item in app.subheader)
    text_input(app, "Название ОП").set_value("Мой первый проект")
    button(app, "Создать").click().run()
    assert not app.exception
    assert len(app.session_state["projects"]) == 1
    sid = app.session_state["selected_session"]
    assert app.session_state["projects"][sid].name == "Мой первый проект"
    assert not app.chat_input[0].proto.disabled
    restored = AppTest.from_file(APP_FILE).run()
    assert restored.session_state["selected_session"] == sid
    assert len(restored.session_state["projects"]) == 1


def test_pencil_edits_its_project_without_switching_active_project(http):
    app = app_with_project()
    first = app.session_state["selected_session"]
    text_input(app, "Название ОП").set_value("Второй проект")
    button(app, "Создать").click().run()
    selected = app.session_state["selected_session"]
    assert not any(item.label == "Редактировать проект" for item in app.expander)
    next(item for item in app.button if item.key == f"edit_{first}").click().run()
    text_input(app, "Название проекта").set_value("Переименован первый")
    button(app, "Сохранить").click().run()
    assert not app.exception
    assert app.session_state["selected_session"] == selected
    assert app.session_state["projects"][first].name == "Переименован первый"
    assert app.session_state["projects"][selected].name == "Второй проект"
    assert "editing_project" not in app.session_state
