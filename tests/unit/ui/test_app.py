import asyncio
import inspect
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote

import httpx
import pytest
import streamlit as st
from starlette.applications import Starlette
from streamlit.proto.BackMsg_pb2 import BackendOperationRequest
from streamlit.runtime.backend_operation_handler import DeferredFileHandler
from streamlit.runtime.media_file_manager import MediaFileManager
from streamlit.runtime.memory_media_file_storage import MemoryMediaFileStorage
from streamlit.runtime.scriptrunner_utils.script_requests import ScriptRequests
from streamlit.runtime.scriptrunner_utils.script_run_context import ThreadState, get_script_run_ctx
from streamlit.runtime.state.safe_session_state import SafeSessionState
from streamlit.testing.v1 import AppTest
from streamlit.testing.v1 import app_test as streamlit_app_test
from streamlit.testing.v1.local_script_runner import LocalScriptRunner
from streamlit.web.server.starlette.starlette_routes import create_media_routes

from edu_doc_agent.events import make_stage_event, make_terminal_event
from ui.models import Message, Run

from .test_api_client import DOC, MESSAGE, QUESTION, RUN, SNAPSHOT

SESSIONS = "/api/v1/sessions"
SESSION_PATH = re.compile(r"^/api/v1/sessions/([^/]+)$")


def composer_text(app):
    sid = app.session_state["selected_session"]
    key = f"attachments_{sid}_{app.session_state['projects'][sid].upload_epoch}"
    return next(widget for widget in app.chat_input if widget.key == key)


def send_text(app, value):
    composer_text(app).set_value(value).run()


def refresh_workspace(app, monkeypatch):
    """Deliver one browser refresh tick in AppTest."""
    register_component = st.components.v2.component
    triggered = False

    def component(name, **kwargs):
        mount = register_component(name, **kwargs)
        if name != "workspace_refresh":
            return mount

        def refresh(**options):
            nonlocal triggered
            state = mount(**options)
            if not triggered:
                triggered = True
                return {"refresh": True}
            return state

        return refresh

    with monkeypatch.context() as patch:
        patch.setattr(st.components.v2, "component", component)
        app.run()
    assert triggered


def refresh_fragment(app, monkeypatch, target):
    """Run a registered fragment with a fragment-scoped rerun request."""
    original_init = LocalScriptRunner.__init__
    original_request = LocalScriptRunner.request_rerun
    fragment_ids = app._fragment_storage.resolve_target(target)
    stored_fragment = app._fragment_storage.lookup(fragment_ids[0])
    fragment_function = inspect.getclosurevars(stored_fragment).nonlocals["non_optional_func"]
    mount_component = fragment_function.__globals__["WORKSPACE_REFRESH"]
    triggered = False
    scoped = False

    def refresh(**options):
        nonlocal triggered
        state = mount_component(**options)
        if not triggered:
            triggered = True
            return {"refresh": True}
        return state

    def request_rerun(runner, rerun_data):
        nonlocal scoped
        if not scoped:
            scoped = True
            rerun_data = replace(
                rerun_data,
                fragment_id_queue=fragment_ids,
                is_fragment_scoped_rerun=True,
            )
        return original_request(runner, rerun_data)

    def initialize(runner, *args, **kwargs):
        original_init(runner, *args, **kwargs)
        # LocalScriptRunner queues a full rerun in __init__. A later fragment
        # request otherwise merges into it and executes the whole app.
        runner._requests = ScriptRequests()

    with monkeypatch.context() as patch:
        patch.setitem(fragment_function.__globals__, "WORKSPACE_REFRESH", refresh)
        patch.setattr(LocalScriptRunner, "__init__", initialize)
        patch.setattr(LocalScriptRunner, "request_rerun", request_rerun)
        app.run()
    assert scoped
    assert triggered == (target == "synchronize_workspace")


def refresh_workspace_fragment(app, monkeypatch):
    refresh_fragment(app, monkeypatch, "synchronize_workspace")


@pytest.fixture(autouse=True)
def unavailable_stream(monkeypatch, streamlit_import_path):
    """Exercise normal polling when the API has no events endpoint."""
    import api_client

    async def missing(self, session_id, run_id):
        raise api_client.APIError("stream unavailable", 404)
        yield

    monkeypatch.setattr(api_client.APIClient, "run_events", missing)


@pytest.fixture
def readers(monkeypatch, streamlit_import_path):
    """AppTest controls progress independently of the synchronous HTTP fixture."""
    import progress

    created = []

    def subscribe(api, key, version):
        reader = Mock(key=key, version=version, closed=False)
        reader.close.side_effect = lambda: setattr(reader, "closed", True)
        reader.poll.return_value = None, False
        created.append(reader)
        return reader

    monkeypatch.setattr(progress, "Subscription", subscribe)
    return created


@pytest.fixture
def http(http):
    """Keep server projects across AppTest instances and count session calls separately."""
    handler, _ = http
    outer = Mock(return_value=httpx.Response(200, json={"items": []}))
    outer.snapshot = None
    outer.sessions = {}
    outer.session_requests = []
    outer.session_error = {}
    outer.on_session_request = None
    outer.session_list_override = None
    runs = {}
    requests = []

    def route(request):
        method, path = request.method, request.url.path
        session_path = SESSION_PATH.fullmatch(path)
        if path == SESSIONS or session_path:
            outer.session_requests.append(request)
            if outer.on_session_request is not None:
                outer.on_session_request(request)
            if (method, path) in outer.session_error:
                return outer.session_error[method, path]
            if path == SESSIONS:
                if method == "GET":
                    if outer.session_list_override is not None:
                        return outer.session_list_override
                    return httpx.Response(200, json={"items": list(outer.sessions.values())[::-1]})
                session_id = f"test-project-{len(outer.sessions) + 1}"
                created_at = "2026-12-06T12:00:00Z"
                metadata = {
                    "session_id": session_id,
                    "created_at": created_at,
                    "updated_at": created_at,
                    **json.loads(request.content),
                }
                outer.sessions[session_id] = metadata
                return httpx.Response(201, json=metadata)
            session_id = session_path[1]
            if session_id not in outer.sessions:
                return httpx.Response(404)
            metadata = outer.sessions[session_id]
            if method == "PATCH":
                metadata.update(json.loads(request.content))
                return httpx.Response(200, json=metadata)
            snapshot = outer.snapshot(request) if callable(outer.snapshot) else outer.snapshot
            if snapshot is None:
                documents = outer(httpx.Request("GET", str(request.url) + "/documents"))
                run = runs.get(session_id)
                snapshot = {
                    "documents": documents.json()["items"],
                    "active_run": run if run and run["status"] in ("queued", "running") else None,
                    "last_run": run,
                }
            return httpx.Response(200, json={**metadata, **snapshot})
        requests.append(request)
        response = outer(request)
        if response.is_success and (path.endswith("/process") or "/runs/" in path):
            runs[path.split("/")[4]] = response.json()
        return response

    handler.side_effect = route
    return outer, requests


APP_FILE = Path(__file__).parents[3] / "ui" / "app.py"


def button(app, label):
    return next(item for item in app.button if item.label == label)


def text_input(app, label):
    return next(item for item in app.text_input if item.label == label)


def select_chat_action(app, session_id, action, monkeypatch):
    mount_component = st.components.v2.component
    selected = False

    def component(name, **kwargs):
        if name == "sidebar_chat_menu":

            def mount(*, key, **options):
                nonlocal selected
                if selected or key != f"project_menu_{session_id}":
                    return {}
                assert any(item["id"] == action for item in options["data"]["actions"])
                selected = True
                return {"action": action}

            return mount
        return mount_component(name, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(st.components.v2, "component", component)
        app.run()


def document_button(app):
    return next(item for item in app.button if item.key == "open_attachments")


def app_with_project():
    """Existing-workspace scenarios start by explicitly creating a project."""
    app = AppTest.from_file(APP_FILE).run()
    if "projects" in app.session_state and not app.session_state["projects"]:
        text_input(app, "Название ОП").set_value("Тестовый проект")
        button(app, "Создать").click().run()
    return app


def test_start_poll_and_rerun_never_posts_again(http, monkeypatch):
    handler, requests = http

    def respond(request):
        if request.method == "POST":
            if request.url.path.endswith("/messages"):
                payload = json.loads(request.content)
                return httpx.Response(201, json={**MESSAGE, **payload, "id": payload["message_id"]})
            return httpx.Response(202, json=RUN)
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = app_with_project()
    send_text(app, "Сверь документы с ФГОС")
    assert not app.exception
    assert app.button(key=f"send_{app.session_state['selected_session']}").disabled  # ждём ответа
    assert app.query_params["run_id"] == "run-1"
    handler.snapshot = {"last_run": {**RUN, "status": "completed"}}
    refresh_workspace(app, monkeypatch)
    app.run()
    assert not app.exception
    assert not app.button(key=f"send_{app.session_state['selected_session']}").disabled
    posts = [request for request in requests if request.method == "POST"]
    assert len(posts) == 2
    assert json.loads(posts[0].content)["content"] == "Сверь документы с ФГОС"
    assert json.loads(posts[1].content) == {
        "message_id": json.loads(posts[0].content)["message_id"]
    }
    handler.session_requests.clear()
    refresh_workspace(app, monkeypatch)
    assert [(r.method, r.url.path) for r in handler.session_requests] == [
        ("GET", SESSIONS),
        ("GET", f"{SESSIONS}/{app.session_state['selected_session']}"),
    ]


def test_idle_chat_refresh_observes_remote_message_documents_and_run(http, monkeypatch):
    handler, requests = http
    handler.sessions["session"] = {"session_id": "session"}
    handler.sessions["other"] = {"session_id": "other"}
    handler.snapshot = {}
    app = AppTest.from_file(APP_FILE)
    app.query_params["session_id"] = "session"
    app.run()
    assert "run_id" not in app.query_params and not app.chat_message

    handler.session_requests.clear()
    handler.snapshot = {
        "active_run": {**RUN, "status": "running"},
        "messages": [MESSAGE],
        "documents": [DOC],
    }
    refresh_workspace(app, monkeypatch)

    assert not app.exception
    assert app.chat_message[0].markdown[0].value == MESSAGE["content"]
    assert document_button(app).label == "Документы · 1"
    assert app.query_params["run_id"] == RUN["run_id"]
    assert any(item.value == "Выполняется…" for item in app.caption)
    assert app.button(key="send_session").disabled
    assert not requests
    assert [(r.method, r.url.path) for r in handler.session_requests] == [
        ("GET", SESSIONS),
        ("GET", f"{SESSIONS}/session"),
    ]

    handler.sessions["other"].update(title="Переименованный проект")
    question = {**MESSAGE, "id": "question", "role": "assistant", "content": QUESTION["question"]}
    handler.snapshot.update(active_run=SNAPSHOT["active_run"], messages=[MESSAGE, question])
    refresh_workspace(app, monkeypatch)
    assert not app.exception
    assert app.sidebar.button(key="select_other").label == "Переименованный проект"
    assert [item.markdown[0].value for item in app.chat_message] == [
        MESSAGE["content"],
        question["content"],
    ]
    assert app.chat_message[-1].button(key="option_q-1_0").label == QUESTION["options"][0]
    assert not composer_text(app).proto.disabled
    assert not requests
    assert all(r.method == "GET" for r in handler.session_requests)


def test_sidebar_refresh_adds_remote_chat_to_initially_empty_session(http, monkeypatch):
    handler, requests = http
    app = AppTest.from_file(APP_FILE).run()
    assert not app.exception and not app.session_state["projects"]

    handler.sessions["created-in-tab-a"] = {
        "session_id": "created-in-tab-a",
        "title": "Создано в другой вкладке",
        "status": "active",
        "pinned": False,
        "created_at": "2026-12-12T10:00:00Z",
        "updated_at": "2026-12-12T10:00:00Z",
    }
    refresh_workspace(app, monkeypatch)

    assert not app.exception
    assert app.session_state["selected_session"] is None
    assert app.sidebar.button(key="select_created-in-tab-a").label == "Создано в другой вкладке"
    assert not any("/created-in-tab-a" in request.url.path for request in handler.session_requests)
    assert all(request.method == "GET" for request in handler.session_requests + requests)


def test_sidebar_refresh_reconciles_metadata_without_replacing_selected_draft(http, monkeypatch):
    handler, requests = http
    app = app_with_project()
    session_id = app.session_state["selected_session"]
    project = app.session_state["projects"][session_id]
    project.draft_text = "Черновик из этой вкладки"
    files = [("local.pdf", b"synthetic local file", "application/pdf")]
    project.draft_files = files
    selected_url = app.query_params["session_id"]
    handler.sessions[session_id].update(
        title="Переименовано в другой вкладке",
        description="Удалённое описание",
        pinned=True,
        updated_at="2026-12-12T11:00:00Z",
    )

    refresh_workspace(app, monkeypatch)

    assert not app.exception
    assert app.session_state["projects"][session_id] is project
    assert project.name == "Переименовано в другой вкладке"
    assert project.description == "Удалённое описание"
    assert project.pinned
    assert project.draft_text == "Черновик из этой вкладки" and project.draft_files == files
    assert app.session_state["selected_session"] == session_id
    assert app.query_params["session_id"] == selected_url
    assert app.sidebar.button(key=f"pin_{session_id}").label == "Открепить чат"
    assert all(request.method == "GET" for request in requests)
    assert [(r.method, r.url.path) for r in handler.session_requests[-2:]] == [
        ("GET", SESSIONS),
        ("GET", f"{SESSIONS}/{session_id}"),
    ]


def test_sidebar_refresh_failure_preserves_last_known_sidebar(http, monkeypatch):
    handler, _ = http
    app = app_with_project()
    session_id = app.session_state["selected_session"]
    project = app.session_state["projects"][session_id]
    handler.session_error["GET", SESSIONS] = httpx.Response(503)
    metadata = handler.sessions[session_id]
    question_message = {
        **MESSAGE,
        "id": "remote-question",
        "role": "assistant",
        "content": QUESTION["question"],
    }
    handler.snapshot = {
        **SNAPSHOT,
        "session_id": session_id,
        "created_at": metadata["created_at"],
        "updated_at": metadata["updated_at"],
        "active_run": {**RUN, "status": "waiting_for_input", "question": QUESTION},
        "messages": [MESSAGE, question_message],
    }
    fragment_id = app._fragment_storage.resolve_target("synchronize_workspace")[0]
    scopes = []

    def assert_fragment_scope(request):
        ctx = get_script_run_ctx()
        scope = tuple(ctx.fragment_ids_this_run or ())
        active_fragment = ThreadState.get().fragment_id
        scopes.append((request.url.path, scope, active_fragment))
        assert scope == (fragment_id,)
        assert active_fragment == fragment_id

    handler.on_session_request = assert_fragment_scope

    refresh_workspace_fragment(app, monkeypatch)

    assert not app.exception
    assert app.session_state["projects"][session_id] is project
    assert app.sidebar.button(key=f"select_{session_id}")
    assert any("последнее известное состояние" in item.value for item in app.error)
    assert app.button(key="option_q-1_0").label == QUESTION["options"][0]
    assert app.query_params["session_id"] == session_id
    assert [(request.method, request.url.path) for request in handler.session_requests[-2:]] == [
        ("GET", SESSIONS),
        ("GET", f"{SESSIONS}/{session_id}"),
    ]
    assert [path for path, _, _ in scopes] == [SESSIONS, f"{SESSIONS}/{session_id}"]

    handler.session_error.clear()
    scopes.clear()
    fragment_id = app._fragment_storage.resolve_target("synchronize_workspace")[0]
    refresh_workspace_fragment(app, monkeypatch)
    assert not app.exception
    assert not any("Список чатов не обновлён" in item.value for item in app.error)
    assert app.button(key="option_q-1_0")
    assert [path for path, _, _ in scopes] == [SESSIONS, f"{SESSIONS}/{session_id}"]


def test_failed_omission_confirmation_preserves_chat_and_local_composer_state(http, monkeypatch):
    handler, _ = http
    app = app_with_project()
    session_id = app.session_state["selected_session"]
    project = app.session_state["projects"][session_id]
    project.draft_text = "Unsent text"
    project.draft_files = [("draft.pdf", b"synthetic draft", "application/pdf")]
    project.selection_mode = True
    project.selected_documents = {"doc-1"}
    selected_url = app.query_params["session_id"]
    handler.sessions.clear()  # The offset listing no longer contains this known ID.
    handler.session_error["GET", f"{SESSIONS}/{session_id}"] = httpx.Response(503)

    refresh_workspace_fragment(app, monkeypatch)

    assert not app.exception
    assert app.session_state["projects"][session_id] is project
    assert app.session_state["selected_session"] == session_id
    assert app.query_params["session_id"] == selected_url
    assert project.draft_text == "Unsent text"
    assert project.draft_files == [("draft.pdf", b"synthetic draft", "application/pdf")]
    assert project.selection_mode and project.selected_documents == {"doc-1"}


def test_live_chat_omitted_by_list_is_reconciled_without_resetting_local_state(http, monkeypatch):
    handler, _ = http
    app = app_with_project()
    session_id = app.session_state["selected_session"]
    project = app.session_state["projects"][session_id]
    project.draft_text = "Unsent text"
    project.draft_files = [("draft.pdf", b"synthetic draft", "application/pdf")]
    project.selection_mode = True
    project.selected_documents = {"doc-1"}
    selected_url = app.query_params["session_id"]
    handler.session_list_override = httpx.Response(200, json={"items": []})
    handler.snapshot = {
        **SNAPSHOT,
        "session_id": session_id,
        "title": "Confirmed live chat",
        "messages": [],
        "documents": [DOC],
    }
    refresh_workspace(app, monkeypatch)

    assert not app.exception
    assert app.session_state["projects"][session_id] is project
    assert project.name == "Confirmed live chat"
    assert project.draft_text == "Unsent text"
    assert project.draft_files == [("draft.pdf", b"synthetic draft", "application/pdf")]
    assert project.selection_mode and project.selected_documents == {"doc-1"}
    assert app.session_state["selected_session"] == session_id
    assert app.query_params["session_id"] == selected_url
    assert [request.url.path for request in handler.session_requests[-3:]] == [
        SESSIONS,
        f"{SESSIONS}/{session_id}",
        f"{SESSIONS}/{session_id}",
    ]


def test_confirmed_missing_chat_keeps_existing_selection_fallback(http, monkeypatch):
    handler, _ = http
    app = app_with_project()
    session_id = app.session_state["selected_session"]
    handler.sessions.pop(session_id)

    refresh_workspace_fragment(app, monkeypatch)

    assert not app.exception
    assert session_id not in app.session_state["projects"]
    assert app.session_state["selected_session"] is None
    assert "session_id" not in app.query_params


def test_refresh_removes_answered_question_actions_and_keeps_history(http, monkeypatch):
    handler, requests = http
    handler.sessions["session"] = {"session_id": "session"}
    question = {**MESSAGE, "id": "question", "role": "assistant", "content": QUESTION["question"]}
    reply = {**MESSAGE, "id": "reply", "sequence": 1, "content": QUESTION["options"][0]}
    handler.snapshot = {**SNAPSHOT, "messages": [MESSAGE, question]}
    app = AppTest.from_file(APP_FILE, default_timeout=10).run()
    assert [item.markdown[0].value for item in app.chat_message] == [
        MESSAGE["content"],
        question["content"],
    ]
    assert app.chat_message[1].button(key="option_q-1_0")
    assert composer_text(app).proto.placeholder.startswith("Ответьте на вопрос")

    handler.snapshot = {
        **SNAPSHOT,
        "active_run": {**RUN, "status": "running"},
        "messages": [MESSAGE, question, reply],
    }
    refresh_workspace(app, monkeypatch)
    assert not app.exception
    assert not any((item.key or "").startswith("option_q-1_") for item in app.button)
    assert [item.markdown[0].value for item in app.chat_message[:3]] == [
        MESSAGE["content"],
        question["content"],
        reply["content"],
    ]
    assert composer_text(app).proto.disabled

    handler.snapshot.update(active_run=None, last_run={**RUN, "status": "cancelled"})
    refresh_workspace(app, monkeypatch)
    assert not app.exception
    assert any(item.value == "Запрос остановлен." for item in app.caption)
    assert not app.button(key="send_session").disabled
    assert all(r.method == "GET" for r in handler.session_requests + requests)


def test_refresh_preserves_local_draft_and_widget_identity(http, monkeypatch):
    handler, requests = http
    handler.sessions["session"] = {"session_id": "session"}
    handler.snapshot = {}
    app = AppTest.from_file(APP_FILE).run()
    project = app.session_state["projects"]["session"]
    # AppTest has no browser textarea. Seed the text saved by the draft bridge.
    project.draft_text = "Локальный черновик"
    files = [("draft.pdf", b"synthetic draft", "application/pdf")]
    picker_key = "composer_files_session_0"
    app.file_uploader(key=picker_key).set_value(files).run()
    composer_id = composer_text(app).proto.id
    picker_id = app.file_uploader(key=picker_key).proto.id

    for run in ({**RUN, "status": "running"}, SNAPSHOT["active_run"], None):
        handler.snapshot = {
            "active_run": run,
            "last_run": None if run else {**RUN, "status": "completed"},
            "messages": [MESSAGE],
        }
        refresh_workspace(app, monkeypatch)
        assert not app.exception
        assert composer_text(app).proto.id == composer_id
        assert not composer_text(app).proto.set_value
        picker = app.file_uploader(key=picker_key)
        assert picker.proto.id == picker_id
        assert [file.name for file in picker.value] == ["draft.pdf"]
        assert project.draft_text == "Локальный черновик"
        assert project.draft_files == files

    assert all(r.method == "GET" for r in handler.session_requests + requests)


def test_sidebar_groups_projects_and_unpins_to_original_position(http, monkeypatch):
    handler, _ = http
    monkeypatch.setattr(st, "context", SimpleNamespace(timezone="UTC"))
    now = datetime.now(UTC)
    days = {"current": 0, "previous": 1, "week": 6, "month": 7, "old": 30, "first": 75}
    for session_id, age in days.items():
        stamp = (now - timedelta(days=age)).isoformat()
        handler.sessions[session_id] = {
            "session_id": session_id,
            "title": session_id,
            "created_at": stamp,
            "updated_at": stamp,
        }
    app = AppTest.from_file(APP_FILE).run()

    def order():
        return [item.key for item in app.sidebar.button if (item.key or "").startswith("select_")]

    def group_labels():
        return [item.value for item in app.sidebar.children.values() if item.type == "caption"]

    expected_order = [f"select_{session_id}" for session_id in days]
    assert not app.exception
    assert app.sidebar[0][0].label == "＋ Новый проект"
    assert not any(item.value == "Проекты" for item in app.sidebar.title)
    assert group_labels() == [
        "Сегодня",
        "Вчера",
        "За последнюю неделю",
        "За последний месяц",
        (now - timedelta(days=30)).strftime("%Y-%m"),
        (now - timedelta(days=75)).strftime("%Y-%m"),
    ]
    assert order() == expected_order

    app.sidebar.button(key="pin_old").click().run()
    assert app.session_state["selected_session"] == "current"
    assert group_labels()[0] == "Закреплённые"
    assert order() == ["select_old", *[key for key in expected_order if key != "select_old"]]
    assert app.sidebar.button(key="pin_old").label == "Открепить чат"

    app.sidebar.button(key="pin_old").click().run()
    assert app.session_state["selected_session"] == "current"
    assert app.sidebar.button(key="pin_old").label == "Закрепить чат"
    assert "Закреплённые" not in group_labels()
    assert order() == expected_order


def test_sidebar_reads_server_pins_in_a_new_session_and_updates_them(http):
    handler, _ = http
    handler.sessions["saved"] = {
        "session_id": "saved",
        "title": "Сохранённый проект",
        "pinned": True,
    }
    app = AppTest.from_file(APP_FILE).run()
    assert not app.exception
    unpin = app.sidebar.button(key="pin_saved")
    assert unpin.label == "Открепить чат"
    assert not unpin.proto.help and unpin.proto.wrap

    unpin.click().run()
    assert not app.exception
    [patch] = [request for request in handler.session_requests if request.method == "PATCH"]
    assert json.loads(patch.content) == {"pinned": False}
    reopened = AppTest.from_file(APP_FILE).run()
    assert not reopened.exception
    pin = reopened.sidebar.button(key="pin_saved")
    assert pin.label == "Закрепить чат"
    assert not pin.proto.help and pin.proto.wrap


def test_pin_failure_shows_safe_error_and_preserves_pin_state(http):
    handler, _ = http
    handler.sessions["saved"] = {
        "session_id": "saved",
        "title": "Сохранённый проект",
        "pinned": False,
    }
    handler.session_error["PATCH", f"{SESSIONS}/saved"] = httpx.Response(
        503, json={"detail": "synthetic upstream failure"}
    )
    app = AppTest.from_file(APP_FILE).run()

    app.sidebar.button(key="pin_saved").click().run()

    assert not app.exception
    assert app.session_state["projects"]["saved"].pinned is False
    assert app.sidebar.button(key="pin_saved").label == "Закрепить чат"
    assert [error.value for error in app.sidebar.error] == [
        "Не удалось изменить закрепление чата. Попробуйте ещё раз."
    ]
    assert "synthetic upstream failure" not in " ".join(error.value for error in app.sidebar.error)


def test_missing_chat_pin_failure_shows_safe_notice_and_removes_stale_row(http):
    handler, _ = http
    handler.sessions["saved"] = {
        "session_id": "saved",
        "title": "Удалённый проект",
        "pinned": True,
    }
    handler.session_error["PATCH", f"{SESSIONS}/saved"] = httpx.Response(
        404, json={"detail": "synthetic missing chat"}
    )
    app = AppTest.from_file(APP_FILE).run()

    app.sidebar.button(key="pin_saved").click().run()

    assert not app.exception
    assert "saved" not in app.session_state["projects"]
    assert not any(item.key == "select_saved" for item in app.sidebar.button)
    assert [error.value for error in app.sidebar.error] == [
        "Не удалось изменить закрепление чата. Попробуйте ещё раз."
    ]
    assert "synthetic missing chat" not in " ".join(error.value for error in app.sidebar.error)


def test_url_restore_and_workspace_switch(http):
    handler, requests = http
    handler.sessions.update(session={"session_id": "session"})
    handler.snapshot = lambda request: SNAPSHOT if request.url.path.endswith("/session") else None

    def respond(request):
        if "/runs/" in request.url.path:
            return httpx.Response(200, json={**RUN, "status": "waiting_for_input"})
        return httpx.Response(200, json={"items": [DOC] if "/session/" in request.url.path else []})

    handler.side_effect = respond
    app = AppTest.from_file(APP_FILE)
    app.query_params.update(session_id="session", run_id="stale-run")
    app.run()
    assert not app.exception
    assert app.query_params["run_id"] == "run-1"
    assert app.session_state["projects"]["session"].documents[0].id == "doc-1"
    document_button(app).click().run()
    assert button(app, "Удалить").disabled
    assert any(item.value == "Дождитесь завершения запуска" for item in app.caption)
    text_input(app, "Название ОП").set_value("Другой проект")
    button(app, "Создать").click().run()
    assert not app.exception
    assert app.session_state["selected_session"] != "session"
    assert "run_id" not in app.query_params
    button(app, "Проект session").click().run()
    assert app.query_params["run_id"] == "run-1"
    assert all(request.method == "GET" for request in requests)


def test_sidebar_reorders_projects_after_new_message(http):
    handler, _ = http
    stamps = {name: f"2026-11-28T10:0{index}:00Z" for index, name in enumerate("cabn")}
    handler.sessions.update(
        a={
            "session_id": "a",
            "title": "Older chat",
            "created_at": stamps["a"],
            "updated_at": stamps["a"],
        },
        b={
            "session_id": "b",
            "title": "Newer chat",
            "created_at": stamps["b"],
            "updated_at": stamps["b"],
        },
        c={
            "session_id": "c",
            "title": "Empty project",
            "created_at": stamps["c"],
            "updated_at": stamps["c"],
        },
    )
    sent = False

    def snapshot(request):
        session_id = request.url.path.rsplit("/", 1)[-1]
        message = {
            **MESSAGE,
            "role": "assistant",
            "created_at": stamps[session_id],
        }
        messages = [message]
        if session_id == "a" and sent:
            messages.append({**MESSAGE, "id": "new-message", "created_at": stamps["n"]})
        return {
            "updated_at": stamps["n"] if session_id == "a" and sent else stamps[session_id],
            "messages": messages,
        }

    def respond(request):
        nonlocal sent
        if request.method == "POST":
            sent = True
            if request.url.path.endswith("/messages"):
                payload = json.loads(request.content)
                return httpx.Response(201, json={**MESSAGE, **payload, "id": payload["message_id"]})
            return httpx.Response(202, json={**RUN, "status": "completed"})
        return httpx.Response(200, json={"items": []})

    handler.snapshot = snapshot
    handler.side_effect = respond
    app = AppTest.from_file(APP_FILE).run()

    def order():
        return [item.key for item in app.sidebar.button if (item.key or "").startswith("select_")]

    assert app.query_params["session_id"] == "b"
    assert order() == ["select_b", "select_a", "select_c"]
    button(app, "Older chat").click().run()
    assert order() == ["select_b", "select_a", "select_c"]
    send_text(app, "Новая реплика")
    assert not app.exception
    assert order() == ["select_a", "select_b", "select_c"]


def test_sidebar_uses_server_tiebreaks_and_url_selection_does_not_reorder(http):
    handler, _ = http
    same = "2026-12-05T10:00:00Z"
    handler.sessions.update(
        a={"session_id": "a", "title": "A", "created_at": same, "updated_at": same},
        b={"session_id": "b", "title": "B", "created_at": same, "updated_at": same},
        c={
            "session_id": "c",
            "title": "C",
            "created_at": "2026-12-05T10:01:00Z",
            "updated_at": same,
        },
    )
    handler.snapshot = lambda request: {}
    app = AppTest.from_file(APP_FILE)
    app.query_params["session_id"] = "a"
    app.run()

    def order():
        return [item.key for item in app.sidebar.button if (item.key or "").startswith("select_")]

    assert app.session_state["selected_session"] == "a"
    assert order() == ["select_c", "select_b", "select_a"]


def test_new_project_moves_to_top_by_server_created_at(http):
    handler, _ = http
    old = "2026-12-05T10:00:00Z"
    handler.sessions["older"] = {
        "session_id": "older",
        "title": "Старый проект",
        "created_at": old,
        "updated_at": old,
        "last_message_at": old,
    }
    handler.snapshot = lambda request: (
        {"messages": [{**MESSAGE, "session_id": "older", "created_at": old}]}
        if request.url.path.endswith("/older")
        else {}
    )
    app = AppTest.from_file(APP_FILE).run()
    app.session_state["create_project_open"] = True
    text_input(app, "Название ОП").set_value("Новый проект")
    button(app, "Создать").click().run()
    assert not app.exception
    selected = app.session_state["selected_session"]
    assert selected != "older"
    assert app.query_params["session_id"] == selected
    assert not app.sidebar.expander[0].proto.expanded
    assert not app.chat_message
    order = [item.key for item in app.sidebar.button if (item.key or "").startswith("select_")]
    assert order[0] == f"select_{selected}"


def test_confirmed_upload_promotes_project_when_document_refresh_fails(http, monkeypatch):
    handler, _ = http
    older = "2026-12-05T10:00:00Z"
    newer = "2026-12-06T11:00:00Z"
    handler.sessions.update(
        older={
            "session_id": "older",
            "title": "Старый",
            "created_at": older,
            "updated_at": older,
        },
        newer={
            "session_id": "newer",
            "title": "Новее",
            "created_at": older,
            "updated_at": newer,
        },
    )
    handler.snapshot = lambda request: {}
    recent_doc = {**DOC, "session_id": "older", "created_at": "2026-12-07T10:00:00Z"}

    def respond(request):
        if request.method == "POST" and request.url.path.endswith("/messages"):
            payload = json.loads(request.content)
            return httpx.Response(
                201, json={**MESSAGE, **payload, "id": payload["message_id"], "run_id": None}
            )
        if request.method == "POST" and request.url.path.endswith("/documents"):
            handler.session_error["GET", f"{SESSIONS}/older"] = httpx.Response(503)
            return httpx.Response(201, json=recent_doc)
        return httpx.Response(200, json={})

    handler.side_effect = respond
    app = AppTest.from_file(APP_FILE)
    app.query_params["session_id"] = "older"
    app.run()
    assert not app.exception
    app.file_uploader[0].set_value(("a.pdf", b"pdf", "application/pdf")).run()
    app.button(key="send_older").click().run()
    order = [item.key for item in app.sidebar.button if (item.key or "").startswith("select_")]
    assert order == ["select_older", "select_newer"]
    assert app.session_state["projects"]["older"].documents == []
    assert any("подтвержд" in item.value for item in app.warning)


def test_failed_process_reports_unknown_run_without_retry(http):
    handler, requests = http

    def respond(request):
        if request.method == "POST" and request.url.path.endswith("/messages"):
            payload = json.loads(request.content)
            return httpx.Response(201, json={**MESSAGE, **payload, "id": payload["message_id"]})
        if request.method == "POST":
            return httpx.Response(409)
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = app_with_project()
    send_text(app, "Сверь документы")
    app.run()
    assert not app.exception
    assert "run_id" not in app.query_params
    assert any("не подтверждён" in item.value for item in app.error)
    assert sum(request.method == "POST" for request in requests) == 2


def test_fresh_tab_can_start_saved_message_after_active_run_finishes(http, monkeypatch):
    handler, requests = http
    other_run = {**RUN, "run_id": "other-run", "status": "running"}
    saved_run = {**RUN, "status": "queued"}
    run = None
    messages = [
        {
            **MESSAGE,
            "id": "files-only",
            "content": "",
            "run_id": None,
            "attachments": [
                {
                    "attachment_id": "attachment-1",
                    "filename": "example.pdf",
                    "kind": "file",
                    "items": [
                        {
                            "upload_id": "upload-1",
                            "filename": "example.pdf",
                            "status": "uploaded",
                        }
                    ],
                }
            ],
        }
    ]

    def snapshot(_request):
        return {
            "messages": messages,
            "active_run": run if run and run["status"] != "completed" else None,
            "last_run": run,
        }

    def respond(request):
        nonlocal run
        if request.method == "POST" and request.url.path.endswith("/messages"):
            payload = json.loads(request.content)
            message = {**MESSAGE, **payload, "id": payload["message_id"], "run_id": None}
            messages.append(message)
            # Another tab takes the slot after this tab loaded its snapshot.
            run = other_run
            return httpx.Response(201, json=message)
        if request.method == "POST" and request.url.path.endswith("/process"):
            if run is other_run and run["status"] == "running":
                return httpx.Response(409)
            [message] = [
                item for item in messages if item["id"] == json.loads(request.content)["message_id"]
            ]
            message["run_id"] = saved_run["run_id"]
            run = saved_run
            return httpx.Response(202, json=run)
        if "/runs/" in request.url.path:
            return httpx.Response(200, json=run)
        return httpx.Response(200, json={"items": []})

    handler.snapshot = snapshot
    handler.side_effect = respond
    original = app_with_project()
    session_id = original.session_state["selected_session"]
    send_text(original, "Сверь документы")
    assert not original.exception
    assert any("Запуск не подтверждён" in item.value for item in original.error)
    message_id = messages[-1]["id"]
    retry_key = f"retry_start_{message_id}"

    fresh = AppTest.from_file(APP_FILE, default_timeout=10)
    fresh.query_params["session_id"] = session_id
    fresh.run()
    assert not fresh.exception
    assert len(fresh.chat_message) == 3  # Two saved messages and the active run.
    assert fresh.chat_message[1].button(key=retry_key).disabled
    assert not fresh.session_state["projects"][session_id].pending_runs
    assert not any(item.key == "retry_start_files-only" for item in fresh.button)

    other_run["status"] = "completed"
    refresh_workspace(fresh, monkeypatch)
    assert not fresh.button(key=retry_key).disabled
    fresh.button(key=retry_key).click().run()
    assert not fresh.exception
    assert fresh.query_params["run_id"] == saved_run["run_id"]
    assert not any((item.key or "").startswith("retry_start_") for item in fresh.button)
    fresh.run()

    posts = [request for request in requests if request.method == "POST"]
    assert [request.url.path.rsplit("/", 1)[-1] for request in posts] == [
        "messages",
        "process",
        "process",
    ]
    expected_process = {"message_id": message_id}
    assert [json.loads(request.content) for request in posts[1:]] == [expected_process] * 2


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
    document_button(app).click().run()
    project = app.session_state["projects"][session_id]
    assert project.downloads["doc-1"] == b"%PDF-synthetic\x00"
    assert any(item.proto.label == "Скачать" for item in app.get("download_button"))
    button(app, "Удалить").click().run()
    assert delete_count == 0
    assert app.button(key="confirm_single_delete").proto.shortcut.casefold() == "enter"
    app.button(key="confirm_single_delete").click().run()
    assert not app.exception
    assert project.documents == []
    assert "doc-1" in project.pending_deletes
    app.run()
    assert delete_count == 1
    button(app, "Повторить удаление").click().run()
    assert not app.exception
    assert delete_count == 2 and project.pending_deletes == {}
    assert not project.downloads
    [notice] = app.session_state["upload_notices"]
    assert notice["text"] == "Файл удалён." and notice["duration"] == 5_000


def test_poll_error_keeps_running_state_and_recovers(http, monkeypatch):
    handler, requests = http
    handler.sessions.update(session={"session_id": "session"})
    handler.snapshot = {**SNAPSHOT, "active_run": {**RUN, "status": "running"}}

    app = AppTest.from_file(APP_FILE)
    app.query_params.update(session_id="session", run_id="run-1")
    app.run()
    handler.session_error["GET", f"{SESSIONS}/session"] = httpx.Response(503, text="private URL")
    refresh_workspace(app, monkeypatch)
    assert not app.exception
    assert app.button(key="send_session").disabled
    project = app.session_state["projects"]["session"]
    assert project.run.status == "running"
    assert project.messages[0].id == MESSAGE["id"]
    assert project.documents[0].id == DOC["id"]
    assert any("последнее известное" in error.value for error in app.error)
    assert not any("private" in error.value for error in app.error)

    handler.session_error.clear()
    handler.snapshot.update(active_run=None, last_run={**RUN, "status": "completed"})
    refresh_workspace(app, monkeypatch)
    assert not app.exception and not app.error
    assert project.run.status == "completed"
    assert any(item.value == "Запрос завершён." for item in app.caption)
    assert not app.button(key="send_session").disabled
    assert all(r.method == "GET" for r in handler.session_requests + requests)


def test_chat_attachments_submit_bytes_once_and_keep_partial_success(http, monkeypatch):
    handler, requests = http
    uploaded = []
    saved = []
    documents = []
    message = "  Проверь документы  "
    handler.snapshot = lambda request: {"messages": saved, "documents": documents}

    def respond(request):
        path = request.url.path
        if request.method == "POST" and path.endswith("/messages"):
            payload = json.loads(request.content)
            entry = {**MESSAGE, **payload, "id": payload["message_id"], "run_id": None}
            saved.append(entry)
            return httpx.Response(201, json=entry)
        if request.method == "POST" and path.endswith("/process"):
            saved[0]["run_id"] = "run-1"
            return httpx.Response(202, json={**RUN, "status": "queued"})
        if request.method == "POST" and path.endswith("/documents"):
            uploaded.append(request.content)
            [entry] = saved
            item = next(
                item
                for attachment in entry["attachments"]
                for item in attachment["items"]
                if item["upload_id"].encode() in request.content
            )
            if len(uploaded) == 2:
                return httpx.Response(413)
            doc = {**DOC, "id": f"doc-{len(uploaded)}", "filename": item["filename"]}
            item.update(status="uploaded", document_id=doc["id"])
            documents.append(doc)
            return httpx.Response(201, json=doc)
        if request.method == "PATCH" and path.endswith("/attachments"):
            [entry] = saved
            stored = {
                attachment["attachment_id"]: attachment for attachment in entry["attachments"]
            }
            for attachment in json.loads(request.content)["attachments"]:
                [item] = stored[attachment["attachment_id"]]["items"]
                [update] = attachment["items"]
                item.update(update)
            return httpx.Response(200, json=entry)
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    handler.side_effect = respond
    app = app_with_project()
    assert not uploaded
    app.file_uploader[0].set_value(
        [
            (name, f"%PDF-{name[0]}".encode(), "application/pdf")
            for name in ("a.pdf", "b.pdf", "c.pdf")
        ]
    ).run()
    send_text(app, message)
    assert not app.exception
    assert len(app.chat_message) == 1
    assert app.chat_message[0].markdown[0].value == message.strip()
    assert len(uploaded) == 3
    assert b"%PDF-a" in uploaded[0] and b"%PDF-b" in uploaded[1]
    [entry] = saved
    assert entry["content"] == message and entry["run_id"] is None
    assert [attachment["items"][0]["status"] for attachment in entry["attachments"]] == [
        "uploaded",
        "rejected",
        "uploaded",
    ]
    assert app.session_state["upload_notices"][0]["warning"]
    app.button(key=f"upload_indicator_{entry['id']}").click().run()
    assert any("b.pdf" in row.value and "Отклонён" in row.value for row in app.text)
    assert any("лимит" in row.value for row in app.caption)
    failed_upload_id = entry["attachments"][1]["items"][0]["upload_id"]
    draft_project = app.session_state["projects"][app.session_state["selected_session"]]
    assert draft_project.draft_text == "" and draft_project.draft_files == []
    assert draft_project.pending_uploads[failed_upload_id] == (
        "b.pdf",
        b"%PDF-b",
        "application/pdf",
    )
    app.button(key=f"retry_saved_uploads_{entry['id']}").click().run()
    assert not app.exception
    assert len(uploaded) == 4 and b"%PDF-b" in uploaded[-1]
    assert failed_upload_id.encode() in uploaded[-1]
    assert sum(b"%PDF-a" in body for body in uploaded) == 1
    assert sum(b"%PDF-c" in body for body in uploaded) == 1
    assert failed_upload_id not in draft_project.pending_uploads
    app.run()
    assert len(uploaded) == 4
    processes = [request for request in requests if request.url.path.endswith("/process")]
    assert len(processes) == 1
    assert json.loads(processes[0].content) == {"message_id": entry["id"]}


def test_workspaces_survive_new_streamlit_session_and_root_url(http):
    handler, _ = http
    app = app_with_project()
    first_id = app.session_state["selected_session"]
    text_input(app, "Название ОП").set_value("Сохранённая область")
    next(item for item in app.text_area if item.label == "Описание").set_value(
        "Сохранённое описание"
    )
    button(app, "Создать").click().run()
    second_id = app.session_state["selected_session"]
    assert second_id != first_id
    refreshed = AppTest.from_file(APP_FILE).run()
    assert not refreshed.exception
    assert refreshed.session_state["selected_session"] == second_id
    assert len(refreshed.session_state["projects"]) == 2
    project = refreshed.session_state["projects"][second_id]
    assert project.name == "Сохранённая область" and project.description == "Сохранённое описание"
    assert not any(caption.value == project.description for caption in refreshed.sidebar.caption)
    assert refreshed.query_params["session_id"] == second_id
    assert [(r.method, r.url.path) for r in handler.session_requests[-2:]] == [
        ("GET", SESSIONS),
        ("GET", f"{SESSIONS}/{second_id}"),
    ]
    again = AppTest.from_file(APP_FILE)
    again.query_params["session_id"] = first_id
    again.run()
    assert again.session_state["selected_session"] == first_id


def test_archive_lists_chats_by_recency_and_restores_to_the_active_list(http, monkeypatch):
    handler, requests = http
    handler.sessions.update(
        old={"session_id": "old", "status": "archived", "updated_at": "2026-12-01T12:00:00Z"},
        recent={"session_id": "recent", "status": "archived", "updated_at": "2026-12-11T12:00:00Z"},
        active={"session_id": "active", "status": "active", "updated_at": "2026-12-12T12:00:00Z"},
    )

    def respond(request):
        if request.url.path == f"{SESSIONS}/recent/restore":
            handler.sessions["recent"].update(status="active", pinned=False)
            return httpx.Response(200, json=handler.sessions["recent"])
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = AppTest.from_file(APP_FILE).run()
    archive = next(item for item in app.sidebar.expander if item.label == "Архив")
    assert [item.key for item in archive.button] == ["select_recent", "select_old"]
    assert not archive.caption

    select_chat_action(app, "recent", "restore", monkeypatch)
    assert not app.exception
    restored = app.session_state["projects"]["recent"]
    assert not restored.archived and not restored.pinned
    assert app.session_state["selected_session"] == "active"
    archive = next(item for item in app.sidebar.expander if item.label == "Архив")
    assert [item.key for item in archive.button] == ["select_old"]
    assert [(r.method, r.url.path) for r in requests] == [("POST", f"{SESSIONS}/recent/restore")]
    reopened = AppTest.from_file(APP_FILE).run()
    assert reopened.sidebar.button(key="select_recent")
    archive = next(item for item in reopened.sidebar.expander if item.label == "Архив")
    assert [item.key for item in archive.button] == ["select_old"]


def test_archived_empty_chat_disables_quick_actions_without_posting(http):
    handler, requests = http
    handler.sessions["archived-empty"] = {
        "session_id": "archived-empty",
        "status": "archived",
        "title": "Пустой архивный чат",
    }
    app = AppTest.from_file(APP_FILE)
    app.query_params["session_id"] = "archived-empty"
    app.run()

    assert not app.exception
    quick_action = button(app, "Что умеет система")
    assert quick_action.proto.disabled
    assert not any(request.url.path.endswith("/process") for request in requests)
    assert all(request.method == "GET" for request in requests)


def test_restore_route_404_keeps_existing_chat_in_the_archive(http, monkeypatch):
    handler, requests = http
    handler.sessions.update(
        archived={"session_id": "archived", "status": "archived"},
        active={"session_id": "active", "status": "active"},
    )

    def respond(request):
        if request.url.path == f"{SESSIONS}/archived/restore":
            return httpx.Response(404, json={"detail": "Not Found"})
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = AppTest.from_file(APP_FILE)
    app.query_params["session_id"] = "archived"
    app.run()
    handler.session_requests.clear()
    select_chat_action(app, "archived", "restore", monkeypatch)

    assert not app.exception
    archive = next(item for item in app.sidebar.expander if item.label == "Архив")
    assert [item.key for item in archive.button] == ["select_archived"]
    assert app.query_params["session_id"] == "archived"
    assert any("Не удалось восстановить" in error.value for error in app.sidebar.error)
    assert [(r.method, r.url.path) for r in handler.session_requests] == [
        ("GET", f"{SESSIONS}/archived")
    ]
    assert [(r.method, r.url.path) for r in requests] == [("POST", f"{SESSIONS}/archived/restore")]


def test_saved_run_is_read_again_after_reload_without_process(http):
    handler, requests = http
    handler.sessions.update(session={"session_id": "session"})
    handler.snapshot = {
        **SNAPSHOT,
        "active_run": None,
        "last_run": {**RUN, "status": "completed"},
    }
    restored = AppTest.from_file(APP_FILE).run()
    assert not restored.exception
    project = restored.session_state["projects"][restored.session_state["selected_session"]]
    assert project.run_id == "run-1" and project.run.status == "completed"
    assert project.documents[0].id == "doc-1"
    assert restored.chat_message[1].markdown[0].value == "Найдено 2 нарушения."
    assert not requests


def test_session_list_failure_allows_retry_without_creating_an_empty_workspace(http):
    handler, _ = http
    handler.sessions.update(session={"session_id": "session"})
    handler.session_error["GET", SESSIONS] = httpx.Response(503, text="private details")
    app = AppTest.from_file(APP_FILE).run()
    assert "projects" not in app.session_state
    assert "Не удалось загрузить список проектов" in app.error[0].value
    assert "private" not in app.error[0].value
    handler.session_error.clear()
    button(app, "Загрузить список снова").click().run()
    assert app.session_state["selected_session"] == "session"
    assert all(request.method == "GET" for request in handler.session_requests)


def test_missing_url_session_is_not_created_and_snapshot_failure_allows_retry(http):
    handler, _ = http
    handler.sessions.update(session={"session_id": "session"})
    handler.session_error["GET", f"{SESSIONS}/session"] = httpx.Response(500)
    app = AppTest.from_file(APP_FILE)
    app.query_params["session_id"] = "unknown"
    app.run()
    assert "Проект из ссылки не найден" in app.warning[0].value
    assert "Не удалось загрузить проект" in app.error[0].value
    assert not any((item.key or "").startswith("attachments_") for item in app.chat_input)
    handler.session_error.clear()
    button(app, "Загрузить проект снова").click().run()
    assert app.query_params["session_id"] == "session"
    assert set(app.session_state["projects"]) == {"session"}
    assert all(request.method == "GET" for request in handler.session_requests)


def test_draft_layout_has_sidebar_projects_chat_plus_and_collapsed_details(http):
    app = app_with_project()
    assert not app.exception
    assert not any(item.value == "Проекты" for item in app.sidebar.title)
    assert (
        next(item for item in app.sidebar.button if item.label == "Тестовый проект").proto.type
        == "tertiary"
    )
    new_project = next(item for item in app.sidebar.expander if item.label == "＋ Новый проект")
    assert [item.label for item in new_project.text_input] == ["Название ОП"]
    assert not new_project.proto.expanded
    labels = {item.label for item in app.expander}
    assert "Технические детали" not in labels and "Сведения о запуске" not in labels
    assert not app.get("button_group")  # вид запроса определяет система
    assert composer_text(app).proto.placeholder.startswith("Попросите проверить документы")
    assert len(app.file_uploader) == 1
    assert not any("Демонстрационные" in item.value for item in app.subheader)


def test_composer_restores_saved_draft_after_chat_switch_without_post(http):
    app = app_with_project()
    first = app.session_state["selected_session"]
    text_input(app, "Название ОП").set_value("Второй проект")
    button(app, "Создать").click().run()
    second = app.session_state["selected_session"]
    app.button(key=f"select_{first}").click().run()
    # AppTest does not execute the browser component that saves text on blur.
    app.session_state["projects"][first].draft_text = "черновик без отправки"
    picker_key = f"composer_files_{first}_0"
    files = [
        ("source.pdf", b"synthetic", "application/pdf"),
        ("second.pdf", b"another", "application/pdf"),
    ]
    app.file_uploader(key=picker_key).set_value(files).run()
    before = len(http[1])
    app.button(key=f"select_{second}").click().run()
    assert app.session_state["projects"][first].draft_text == "черновик без отправки"
    assert app.session_state["projects"][first].draft_files == files
    app.button(key=f"select_{first}").click().run()
    assert composer_text(app).proto.value == "черновик без отправки"
    picker = app.file_uploader(key=picker_key)
    assert [file.name for file in picker.value] == ["source.pdf", "second.pdf"]
    picker.set_value(files[1:]).run()
    assert app.session_state["projects"][first].draft_files == files[1:]
    assert len(http[1]) == before


def test_text_is_sent_and_dialog_comes_from_server(http):
    handler, requests = http

    def respond(request):
        if request.method == "POST" and request.url.path.endswith("/messages"):
            payload = json.loads(request.content)
            return httpx.Response(201, json={**MESSAGE, **payload, "id": payload["message_id"]})
        if request.method == "POST":
            return httpx.Response(202, json=RUN)
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = app_with_project()
    handler.snapshot = lambda request: {
        **SNAPSHOT,
        "session_id": request.url.path.rsplit("/", 1)[-1],
        "active_run": None,
        "last_run": {**RUN, "status": "completed"},
        "documents": [],
    }
    send_text(app, "Какие компетенции в РПД?")
    assert not app.exception
    posts = [request for request in requests if request.method == "POST"]
    created = json.loads(posts[0].content)
    assert created["content"] == "Какие компетенции в РПД?"
    assert created["attachments"] == []
    assert json.loads(posts[1].content) == {"message_id": created["message_id"]}
    assert [message.name for message in app.chat_message] == ["user", "assistant"]
    assert app.chat_message[1].markdown[0].value == "Найдено 2 нарушения."


def test_new_project_requires_name_and_keeps_existing_workspaces(http):
    app = app_with_project()
    first = app.session_state["selected_session"]
    app.session_state["create_project_open"] = True
    text_input(app, "Название ОП").set_value("   ")
    button(app, "Создать").click().run()
    assert len(app.session_state["projects"]) == 1
    assert app.session_state["selected_session"] == first
    assert app.sidebar.expander[0].proto.expanded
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
    assert not requests  # The snapshot contains metadata; the panel has not fetched bytes.
    document_button(app).click().run()
    assert app.session_state["attachments_open"]
    assert len(app.get("download_button")) == 4
    assert len(requests) == 3
    assert all(not item.proto.disabled for item in app.get("download_button"))
    assert any(item.value == "#### Прикреплённые документы" for item in app.markdown)
    for label in ("Выбрать", "Обновить список", "Закрыть прикреплённые документы"):
        assert button(app, label).proto.help == label
    assert not any(item.label == "Подготовить скачивание" for item in app.button)
    app.run()
    assert len(requests) == 3  # Cached immutable bytes survive reruns.
    button(app, "Закрыть прикреплённые документы").click().run()
    assert (
        not app.get("download_button")
        and len([x for x in app.chat_input if x.key and x.key.startswith("attachments_")]) == 1
    )
    document_button(app).click().run()
    assert len(app.get("download_button")) == 4 and len(requests) == 3


def test_unavailable_file_has_disabled_download_and_safe_error(http):
    handler, requests = http

    def respond(request):
        if request.url.path.endswith("/documents"):
            return httpx.Response(200, json={"items": [DOC]})
        return httpx.Response(500, text="private internal details")

    handler.side_effect = respond
    app = app_with_project()
    document_button(app).click().run()
    assert not app.exception
    assert next(
        item for item in app.get("download_button") if item.proto.label == "Скачать"
    ).proto.disabled
    all_button = next(
        item for item in app.get("download_button") if item.proto.label == "Скачать все"
    )
    assert all_button.proto.disabled
    assert any("Скачивание недоступно" in caption.value for caption in app.caption)
    assert not any("private" in caption.value for caption in app.caption)


def test_bulk_download_selection_and_unavailable_file(http):
    handler, _ = http
    documents = [{**DOC, "id": f"doc-{i}", "filename": f"file-{i}.pdf"} for i in range(2)]

    def respond(request):
        if request.url.path.endswith("/documents"):
            return httpx.Response(200, json={"items": documents})
        if request.url.path.endswith("doc-1"):
            return httpx.Response(500)
        return httpx.Response(200, content=b"data")

    handler.side_effect = respond
    app = app_with_project()
    document_button(app).click().run()
    button(app, "Выбрать").click().run()

    def bulk(label):
        return next(item for item in app.get("download_button") if item.proto.label == label)

    assert bulk("Скачать все").proto.disabled
    assert bulk("Скачать выбранные").proto.disabled
    app.checkbox[0].check().run()
    assert not bulk("Скачать выбранные").proto.disabled
    app.checkbox[1].check().run()
    assert bulk("Скачать выбранные").proto.disabled
    button(app, "Закрыть прикреплённые документы").click().run()
    document_button(app).click().run()
    project = app.session_state["projects"][app.session_state["selected_session"]]
    assert not project.selection_mode and not project.selected_documents
    assert not app.checkbox


def test_server_dialog_question_buttons_and_isolation_by_project(http):
    handler, requests = http
    first = {"id": None}
    handler.side_effect = lambda request: (
        httpx.Response(202, json={**RUN, "status": "queued"})
        if request.method == "POST"
        else httpx.Response(200, json={"items": []})
    )

    def snapshot(request):
        session_id = request.url.path.rsplit("/", 1)[-1]
        if session_id != first["id"]:
            return None
        question = {
            **MESSAGE,
            "id": "m-2",
            "role": "assistant",
            "content": QUESTION["question"],
            "created_at": "2026-11-28T10:02:00Z",
        }
        return {**SNAPSHOT, "session_id": session_id, "messages": [MESSAGE, question]}

    handler.snapshot = snapshot
    app = AppTest.from_file(APP_FILE).run()
    text_input(app, "Название ОП").set_value("Тестовый проект")
    first["id"] = None
    button(app, "Создать").click().run()
    first["id"] = app.session_state["selected_session"]
    app.session_state["projects"][first["id"]].documents_loaded = False
    app.run()
    assert [message.name for message in app.chat_message] == ["user", "assistant"]
    assert app.chat_message[1].markdown[0].value == QUESTION["question"]
    assert app.chat_message[1].button(key="cancel_run-1")
    assert composer_text(app).proto.placeholder.startswith("Ответьте на вопрос")
    app.chat_message[1].button(key="option_q-1_0").click().run()
    assert not app.exception
    reply = next(request for request in requests if request.url.path.endswith("/reply"))
    assert json.loads(reply.content) == {"question_id": "q-1", "answer": "Применить"}
    text_input(app, "Название ОП").set_value("Другой проект")
    button(app, "Создать").click().run()
    assert not app.chat_message
    assert any("Чем помочь" in item.value for item in app.markdown)


@pytest.mark.parametrize(
    ("action", "expected_answer"),
    [
        ("Применить выбранные", "Применить выбранные: 1, 3"),
        ("Применить все", "Применить"),
    ],
)
def test_confirmation_edit_groups_submit_through_reply(http, monkeypatch, action, expected_answer):
    handler, requests = http
    handler.sessions["session"] = {"session_id": "session"}
    explanation = "Связанные правки нужно применить вместе."
    preview = f"{explanation}\n\nПредлагаемое изменение:\n1. Первая\n2. Вторая\n3. Третья"
    question = {
        **QUESTION,
        "question": preview,
        "options": [*QUESTION["options"], "Завершить исправления"],
        "edits": ["Первая", "Вторая", "Третья"],
    }
    handler.snapshot = {
        **SNAPSHOT,
        "active_run": {**RUN, "status": "waiting_for_input", "question": question},
        "messages": [
            MESSAGE,
            {**MESSAGE, "id": "m-2", "role": "assistant", "content": preview},
        ],
    }
    handler.side_effect = lambda request: (
        httpx.Response(202, json=RUN)
        if request.url.path.endswith("/reply")
        else httpx.Response(200, json={"items": []})
    )
    app = AppTest.from_file(APP_FILE)
    app.query_params["session_id"] = "session"
    app.run()
    assert not app.exception
    assert explanation in [item.value for item in app.markdown]
    assert any(item.value == preview for item in app.expander[0].markdown)
    assert [item.label for item in app.checkbox] == [r"1\. Первая", r"2\. Вторая", r"3\. Третья"]
    assert not any(item.value for item in app.checkbox)
    assert button(app, "Применить выбранные").disabled
    assert button(app, "Отклонить")
    assert button(app, "Завершить исправления")
    assert composer_text(app).proto.placeholder.startswith("Ответьте на вопрос")

    if action == "Применить выбранные":
        app.checkbox(key="edit_q-1_2").check().run()
        refresh_workspace(app, monkeypatch)
        assert app.checkbox(key="edit_q-1_2").value

        question["question_id"] = "q-2"
        refresh_workspace(app, monkeypatch)
        assert not any(item.value for item in app.checkbox)
        assert button(app, "Применить выбранные").disabled
        app.checkbox(key="edit_q-2_1").check()
        app.checkbox(key="edit_q-2_3").check().run()
        assert not button(app, "Применить выбранные").disabled
        assert any(item.value == "Выбрано 2 из 3" for item in app.caption)

    button(app, action).click().run()

    assert not app.exception
    reply = next(request for request in requests if request.url.path.endswith("/reply"))
    assert json.loads(reply.content) == {
        "question_id": question["question_id"],
        "answer": expected_answer,
    }


def test_history_files_download_on_demand_under_the_final_reply(http, monkeypatch):
    handler, requests = http
    monkeypatch.setenv("API_URL", "http://api:8000")
    media_storage = MemoryMediaFileStorage("/media")
    media_manager = MediaFileManager(media_storage)
    monkeypatch.setattr(streamlit_app_test, "MediaFileManager", lambda storage: media_manager)

    handler.sessions["session"] = {"session_id": "session"}
    protocol = {
        **DOC,
        "filename": "Протокол.docx",
        "kind": "check_protocol",
        "run_id": "run-1",
        "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    corrected = {**protocol, "id": "doc-2", "filename": "РПД.docx", "kind": "corrected_document"}
    question = {**MESSAGE, "id": "m-2", "role": "assistant", "content": QUESTION["question"]}
    answer = {**MESSAGE, "id": "m-3", "sequence": 1, "content": "Применить"}
    reply = {**question, "id": "m-4", "sequence": 1, "content": "Проверка завершена."}
    handler.snapshot = {
        **SNAPSHOT,
        "active_run": None,
        "last_run": {**RUN, "status": "completed"},
        "messages": [MESSAGE, question, answer, reply],
        "documents": [protocol, corrected],
    }
    contents = {"doc-1": b"synthetic protocol", "doc-2": b"synthetic correction"}
    handler.side_effect = lambda request: httpx.Response(
        200, content=contents[request.url.path.rsplit("/", 1)[-1]]
    )

    app = AppTest.from_file(APP_FILE, default_timeout=10).run()

    assert not app.exception
    assert not app.session_state["attachments_open"]
    assert not requests
    assert app.chat_message[3].markdown[0].value == reply["content"]
    downloads = app.chat_message[3].get("download_button")
    assert len(downloads) == len(app.get("download_button")) == 2
    assert [download.key for download in downloads] == [
        "output_session_doc-1",
        "output_session_doc-2",
    ]
    assert not app.button(key=f"send_{app.session_state['selected_session']}").disabled

    # AppTest cannot click a download button. Send the same backend operation as the browser.
    download_handler = DeferredFileHandler(lambda: media_manager)
    media_app = Starlette(routes=create_media_routes(media_storage, base_url=None))

    async def verify_downloads():
        transport = httpx.ASGITransport(app=media_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ui:8501") as browser:
            for download, document in zip(downloads, [protocol, corrected], strict=True):
                assert not download.proto.disabled and download.proto.deferred_file_id
                click = BackendOperationRequest(request_id=download.key)
                click.deferred_file.file_id = download.proto.deferred_file_id
                result = await download_handler.handle(click, session_id="test-session")
                assert not result.error_msg
                response = await browser.get(result.deferred_file.url)
                assert response.status_code == 200
                assert response.content == contents[document["id"]]
                assert response.headers["content-type"] == document["content_type"]
                assert unquote(response.headers["content-disposition"]) == (
                    f"attachment; filename*=utf-8''{document['filename']}"
                )

    asyncio.run(verify_downloads())
    assert [(request.method, str(request.url)) for request in requests] == [
        ("GET", f"http://api:8000{SESSIONS}/session/documents/{doc_id}") for doc_id in contents
    ]


def test_document_shortcut_opens_panel_and_upload_hint_stays_in_panel(http):
    app = app_with_project()
    assert not app.get("popover")
    assert document_button(app).label == "Документы · 0"
    assert composer_text(app).proto.placeholder.startswith("Попросите проверить документы")
    assert not any("через ＋" in caption.value for caption in app.caption)
    assert document_button(app).proto.type == "tertiary"
    assert document_button(app).proto.icon == ":material/folder_open:"
    document_button(app).click().run()
    assert app.session_state["attachments_open"]
    assert not app.get("popover")
    assert any("через ＋" in caption.value for caption in app.caption)
    assert any(item.value == "#### Прикреплённые документы" for item in app.markdown)
    assert button(app, "Обновить список").key != button(app, "Закрыть прикреплённые документы").key
    project = app.session_state["projects"][app.session_state["selected_session"]]
    project.selection_mode = True
    project.selected_documents.add("stale-selection")
    button(app, "Закрыть прикреплённые документы").click().run()
    assert document_button(app).label == "Документы · 0"
    assert not app.session_state["attachments_open"]
    assert not project.selection_mode and not project.selected_documents


def test_edit_project_retains_identity_and_documents_and_survives_reload(http, monkeypatch):
    from ui.models import Document

    handler, _ = http
    app = app_with_project()
    first_id = app.session_state["selected_session"]
    text_input(app, "Название ОП").set_value("Второй проект")
    button(app, "Создать").click().run()
    selected = app.session_state["selected_session"]
    project = app.session_state["projects"][selected]
    project.documents = [Document(**{**DOC, "session_id": selected})]
    project.pending_deletes = {"pending-document": "synthetic.pdf"}
    select_chat_action(app, selected, "edit", monkeypatch)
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
    patch = handler.session_requests[-1]
    assert (patch.method, patch.url.path) == ("PATCH", f"{SESSIONS}/{selected}")
    assert json.loads(patch.content) == {"title": "Обновлённое название", "description": "Описание"}
    restored = AppTest.from_file(APP_FILE).run()
    assert not restored.exception
    assert restored.session_state["selected_session"] == selected
    assert restored.session_state["projects"][selected].name == "Обновлённое название"
    assert restored.session_state["projects"][selected].description == "Описание"


def test_edit_project_rejects_blank_name_without_changing_saved_data(http, monkeypatch):
    handler, _ = http
    app = app_with_project()
    sid = app.session_state["selected_session"]
    select_chat_action(app, sid, "edit", monkeypatch)
    text_input(app, "Название проекта").set_value("   ")
    next(item for item in app.text_area if item.label == "Описание проекта").set_value(
        "Не сохранять"
    )
    button(app, "Сохранить").click().run()
    assert app.session_state["projects"][sid].name == "Тестовый проект"
    assert app.session_state["projects"][sid].description == ""
    assert not any(request.method == "PATCH" for request in handler.session_requests)
    assert any("Введите название проекта" in warning.value for warning in app.warning)


def test_empty_database_has_no_automatic_project(http):
    handler, requests = http
    app = AppTest.from_file(APP_FILE).run()
    assert not app.exception
    assert app.session_state["projects"] == {}
    assert app.session_state["selected_session"] is None
    assert "session_id" not in app.query_params
    assert not requests
    assert [(r.method, r.url.path) for r in handler.session_requests] == [("GET", SESSIONS)]
    assert not any((item.key or "").startswith("send_") for item in app.button)
    assert any(item.value == "Создайте проект" for item in app.subheader)
    assert "Создайте проект, чтобы начать работу." not in [
        item.value for item in app.sidebar.caption
    ]
    text_input(app, "Название ОП").set_value("Мой первый проект")
    button(app, "Создать").click().run()
    assert not app.exception
    assert len(app.session_state["projects"]) == 1
    sid = app.session_state["selected_session"]
    assert app.session_state["projects"][sid].name == "Мой первый проект"
    assert not app.button(key=f"send_{app.session_state['selected_session']}").disabled
    restored = AppTest.from_file(APP_FILE).run()
    assert restored.session_state["selected_session"] == sid
    assert len(restored.session_state["projects"]) == 1


def test_unconfirmed_create_and_edit_do_not_change_local_project_metadata(http, monkeypatch):
    handler, _ = http
    app = app_with_project()
    sid = app.session_state["selected_session"]
    handler.session_error["POST", SESSIONS] = httpx.Response(503)
    text_input(app, "Название ОП").set_value("Новый")
    button(app, "Создать").click().run()
    assert set(app.session_state["projects"]) == {sid}
    assert "Не удалось подтвердить создание" in app.error[0].value
    handler.session_error["PATCH", f"{SESSIONS}/{sid}"] = httpx.Response(503)
    select_chat_action(app, sid, "edit", monkeypatch)
    text_input(app, "Название проекта").set_value("Новое название")
    button(app, "Сохранить").click().run()
    assert app.session_state["projects"][sid].name == "Тестовый проект"
    assert "Не удалось подтвердить сохранение" in app.error[0].value


def test_chat_menu_edits_its_project_without_switching_active_project(http, monkeypatch):
    app = app_with_project()
    first = app.session_state["selected_session"]
    text_input(app, "Название ОП").set_value("Второй проект")
    button(app, "Создать").click().run()
    selected = app.session_state["selected_session"]
    assert not any(item.label == "Редактировать проект" for item in app.expander)
    select_chat_action(app, first, "edit", monkeypatch)
    text_input(app, "Название проекта").set_value("Переименован первый")
    button(app, "Сохранить").click().run()
    assert not app.exception
    assert app.session_state["selected_session"] == selected
    assert app.session_state["projects"][first].name == "Переименован первый"
    assert app.session_state["projects"][selected].name == "Второй проект"
    assert "editing_project" not in app.session_state


def test_zip_chat_upload_reopens_with_skipped_files_and_never_reposts(http):
    from .test_archives import make_zip

    handler, requests = http
    sent = []
    saved = []
    documents = []
    handler.snapshot = lambda request: {"messages": saved, "documents": documents}

    def respond(request):
        path = request.url.path
        if request.method == "POST" and path.endswith("/messages"):
            payload = json.loads(request.content)
            message = {**MESSAGE, **payload, "id": payload["message_id"], "run_id": None}
            saved.append(message)
            return httpx.Response(201, json=message)
        if request.method == "POST" and path.endswith("/documents"):
            sent.append(request)
            [message] = saved
            [archive] = message["attachments"]
            item = next(
                item for item in archive["items"] if item["upload_id"].encode() in request.content
            )
            doc = {**DOC, "id": f"zip-doc-{len(sent)}", "filename": item["filename"].split("/")[-1]}
            item.update(status="uploaded", document_id=doc["id"])
            documents.append(doc)
            return httpx.Response(201, json=doc)
        if request.method == "PATCH" and path.endswith("/attachments"):
            return httpx.Response(200, json=saved[0])
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    handler.side_effect = respond
    app = app_with_project()
    content = make_zip(
        [
            ("folder/plan.pdf", b"synthetic-plan"),
            ("rpd.docx", b"synthetic-rpd"),
            ("Очень-длинное-начало" + "x" * 70 + ".txt", b"ignore"),
            ("second.png", b"ignore"),
            ("third.exe", b"ignore"),
            ("fourth.json", b"ignore"),
        ]
    )
    app.file_uploader[0].set_value(("package.zip", content, "application/zip")).run()
    app.button(key=f"send_{app.session_state['selected_session']}").click().run()
    assert not app.exception
    assert len(sent) == 2
    assert b'filename="plan.pdf"' in sent[0].content and b"synthetic-plan" in sent[0].content
    assert b'filename="rpd.docx"' in sent[1].content and b"synthetic-rpd" in sent[1].content
    assert all(b'filename="package.zip"' not in request.content for request in sent)
    [message] = saved
    [archive] = message["attachments"]
    assert archive["filename"] == "package.zip"
    assert [(item["filename"], item["status"]) for item in archive["items"]] == [
        ("folder/plan.pdf", "uploaded"),
        ("rpd.docx", "uploaded"),
        ("Очень-длинное-начало" + "x" * 70 + ".txt", "skipped"),
        ("second.png", "skipped"),
        ("third.exe", "skipped"),
        ("fourth.json", "skipped"),
    ]
    [notice] = app.session_state["upload_notices"]
    app.run()
    assert app.session_state["upload_notices"] == [notice]
    reopened = AppTest.from_file(APP_FILE).run()
    assert not reopened.exception and len(reopened.chat_message) == 1
    assert "upload_notices" not in reopened.session_state
    reopened.button(key=f"upload_indicator_{message['id']}").click().run()
    assert any("fourth.json" in row.value and "Пропущен" in row.value for row in reopened.text)
    assert len(sent) == 2
    assert not any(request.url.path.endswith("/process") for request in requests)


def test_cancel_pending_is_shown_until_terminal_poll(http, monkeypatch, readers):
    handler, _ = http
    pending = {
        **RUN,
        "status": "running",
        "cancel_requested_at": "2026-12-12T10:00:00Z",
    }

    def respond(request):
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json=pending)
        return httpx.Response(200, json={"items": []})

    handler.side_effect = respond
    app = app_with_project()
    sid = app.session_state["selected_session"]
    project = app.session_state["projects"][sid]
    project.run = Run(**{**RUN, "session_id": sid, "status": "running"})
    project.run_id = "run-1"
    app.run()
    readers[0].poll.return_value = make_stage_event("check_llm", current=1, total=2), False
    app.button(key="cancel_run-1").click().run()
    assert not app.exception
    assert not app.get("progress")
    assert any(item.value == "Отменяем…" for item in app.caption)
    assert not any(item.key == "cancel_run-1" for item in app.button)

    readers[0].poll.return_value = make_stage_event("report", current=24, total=24), False
    refresh_fragment(app, monkeypatch, "run_progress")
    assert not app.get("progress")
    assert any(item.value == "Отменяем…" for item in app.caption)

    handler.snapshot = {"last_run": {**RUN, "status": "cancelled"}}
    refresh_workspace(app, monkeypatch)
    assert not app.exception
    assert any(item.value == "Запрос остановлен." for item in app.caption)
    assert not any(item.value == "Отменяем…" for item in app.caption)


def test_delete_confirmation_shows_full_name_and_cancel_sends_no_delete(http):
    handler, requests = http
    filename = "Очень длинное имя <документа> " + "подробное название " * 12 + ".pdf"
    document = {**DOC, "filename": filename}

    def respond(request):
        if request.url.path.endswith("/documents"):
            return httpx.Response(200, json={"items": [document]})
        return httpx.Response(200, content=b"synthetic file")

    handler.side_effect = respond
    app = app_with_project()
    assert document_button(app).label == "Документы · 1"
    document_button(app).click().run()
    displayed = next(item for item in app.markdown if item.proto.help == filename)
    assert "Очень длинное имя &lt;документа&gt;" in displayed.value
    assert ".pdf</bdi>" in displayed.value
    button(app, "Удалить").click().run()
    assert not app.exception
    assert [
        item.label
        for item in app.button
        if item.label == "Отмена" or item.key == "confirm_single_delete"
    ] == [
        "Отмена",
        "Удалить",
    ]
    assert any(item.value == filename for item in app.text)
    assert not any(item.value.startswith("Проект:") for item in app.text)
    assert any("документ проекта" in item.value for item in app.markdown)
    assert not any(request.method == "DELETE" for request in requests)
    app.run()
    assert not any(request.method == "DELETE" for request in requests)
    button(app, "Отмена").click().run()
    assert "deleting_document" not in app.session_state
    assert len(app.session_state["projects"][app.session_state["selected_session"]].documents) == 1
    assert not any(request.method == "DELETE" for request in requests)


def test_document_sizes_use_kib_and_mib(http):
    handler, requests = http
    documents = [
        {**DOC, "id": "small", "size_bytes": 512},
        {**DOC, "id": "large", "size_bytes": 2 * 1024 * 1024},
    ]
    handler.side_effect = lambda request: (
        httpx.Response(200, json={"items": documents})
        if request.url.path.endswith("/documents")
        else httpx.Response(200, content=b"synthetic")
    )
    app = app_with_project()
    assert document_button(app).label == "Документы · 2"
    document_button(app).click().run()
    assert any(item.value.startswith("0.5 КиБ · ") for item in app.caption)
    assert any(item.value.startswith("2.0 МиБ · ") for item in app.caption)


def test_document_panel_shows_generated_files_with_badge_and_input_without_it(http):
    handler, requests = http
    documents = [
        {**DOC, "id": "input", "filename": "Входной.docx", "kind": "input"},
        {
            **DOC,
            "id": "corrected",
            "filename": "Исправленный.docx",
            "kind": "corrected_document",
            "run_id": "run-1",
        },
        {
            **DOC,
            "id": "protocol",
            "filename": "Протокол.docx",
            "kind": "check_protocol",
            "run_id": "run-1",
        },
    ]
    handler.side_effect = lambda request: (
        httpx.Response(200, json={"items": documents})
        if request.url.path.endswith("/documents")
        else httpx.Response(200, content=b"synthetic file")
    )
    app = app_with_project()
    document_button(app).click().run()

    assert not app.exception
    panel_downloads = [
        item for item in app.get("download_button") if item.key and item.key.startswith("download_")
    ]
    assert len(panel_downloads) == 3
    markup = "\n".join(item.value for item in app.markdown)
    assert "Входно</bdi>" in markup and "й.docx</bdi>" in markup
    assert markup.count("Сгенерирован") == 2
    assert (
        markup.count(
            '<div class="generated-badge">Сгенерирован</div><div class="attachment-filename">'
        )
        == 2
    )
    session_id = app.session_state["selected_session"]
    generated_delete_keys = {
        f"delete_{session_id}_corrected",
        f"delete_{session_id}_protocol",
    }
    assert not any(item.key in generated_delete_keys for item in app.button)
    button(app, "Выбрать").click().run()
    button(app, "Выбрать все").click().run()
    project = app.session_state["projects"][app.session_state["selected_session"]]
    assert project.selected_documents == {"input", "corrected", "protocol"}
    assert len(app.checkbox) == 3
    assert not any(
        item.key
        and item.key
        in {
            f"download_{session_id}_input",
            f"download_{session_id}_corrected",
            f"download_{session_id}_protocol",
        }
        for item in app.get("download_button")
    )
    assert not any(
        item.key
        in {
            f"delete_{session_id}_input",
            f"delete_{session_id}_corrected",
            f"delete_{session_id}_protocol",
        }
        for item in app.button
    )
    delete_selected = button(app, "Удалить выбранные")
    assert delete_selected.disabled
    assert delete_selected.proto.help == "Сгенерированные файлы нельзя удалить"
    downloaded_ids = {
        request.url.path.rsplit("/", 1)[-1] for request in requests if request.method == "GET"
    }
    assert downloaded_ids >= {"input", "corrected", "protocol"}


def test_generated_file_delete_removes_panel_and_history_download(http):
    handler, requests = http
    generated = {
        **DOC,
        "id": "protocol",
        "filename": "Протокол.docx",
        "kind": "check_protocol",
        "run_id": "run-1",
    }
    documents = [generated]
    handler.snapshot = lambda request: {
        **SNAPSHOT,
        "active_run": None,
        "last_run": {**RUN, "status": "completed"},
        "documents": documents,
    }

    def respond(request):
        if request.method == "DELETE":
            documents.clear()
            return httpx.Response(204)
        if request.url.path.endswith("/documents"):
            return httpx.Response(200, json={"items": documents})
        return httpx.Response(200, content=b"synthetic protocol")

    handler.side_effect = respond
    app = app_with_project()
    session_id = app.session_state["selected_session"]
    assert any(item.key == f"output_{session_id}_protocol" for item in app.get("download_button"))
    document_button(app).click().run()
    assert any(item.key == f"download_{session_id}_protocol" for item in app.get("download_button"))
    assert not any(item.key == f"delete_{session_id}_protocol" for item in app.button)
    documents.clear()
    button(app, "Обновить список").click().run()

    assert not app.exception
    project = app.session_state["projects"][session_id]
    assert project.documents == [] and project.outputs == [] and not project.downloads
    assert not any(
        item.key == f"output_{session_id}_protocol" for item in app.get("download_button")
    )
    assert not any(request.method == "DELETE" for request in requests)


def test_delete_confirmation_rechecks_active_run_before_sending_request(http):
    from ui.models import Run

    handler, requests = http
    handler.side_effect = lambda request: (
        httpx.Response(200, json={"items": [DOC]})
        if request.url.path.endswith("/documents")
        else httpx.Response(200, content=b"synthetic")
    )
    app = app_with_project()
    document_button(app).click().run()
    button(app, "Удалить").click().run()
    sid = app.session_state["selected_session"]
    app.session_state["projects"][sid].run = Run(**{**RUN, "session_id": sid, "status": "running"})
    app.run()
    assert not app.exception
    assert app.button(key="confirm_single_delete").disabled
    assert any(item.value == "Дождитесь завершения запуска" for item in app.caption)
    assert not any(request.method == "DELETE" for request in requests)
    button(app, "Отмена").click().run()


def test_failed_attachment_empty_submit_does_not_create_a_bubble_or_http_request(http, monkeypatch):
    handler, requests = http
    app = app_with_project()
    sid = app.session_state["selected_session"]
    before = len(requests)
    epoch = app.session_state["projects"][sid].upload_epoch
    app.button(key=f"send_{sid}").click().run()
    assert not app.exception
    assert not app.chat_message
    assert app.session_state["projects"][sid].upload_epoch == epoch
    assert len(requests) == before
    assert any("Пустое сообщение не отправлено" in item.value for item in app.warning)
    assert any("оно не загрузилось" in item.value for item in app.warning)
    app.run()
    assert not app.chat_message and len(requests) == before


def test_whitespace_only_submit_is_not_saved_as_a_local_message(http):
    handler, requests = http
    app = app_with_project()
    before = len(requests)
    send_text(app, "   ")
    assert not app.exception
    assert not app.chat_message and len(requests) == before
    assert any("Пустое сообщение не отправлено" in item.value for item in app.warning)


def test_chat_file_limit_matches_streamlit_upload_server_configuration(http, monkeypatch):
    from streamlit import config

    original = config.get_option
    monkeypatch.setattr(
        config, "get_option", lambda key: 37 if key == "server.maxUploadSize" else original(key)
    )
    app = app_with_project()
    assert not app.exception
    # The upload limit is supplied by Streamlit's file uploader.
    assert len(app.file_uploader) == 1


def test_bulk_selection_confirmation_cancel_partial_deletion_and_no_replay(http):
    handler, requests = http
    documents = [{**DOC, "id": f"doc-{n}", "filename": f"synthetic-{n}.pdf"} for n in range(3)]
    visible = {doc["id"] for doc in documents}
    deleted = []

    def respond(request):
        if request.method == "DELETE":
            doc_id = request.url.path.rsplit("/", 1)[-1]
            deleted.append(doc_id)
            if doc_id != "doc-2":
                visible.discard(doc_id)
            return httpx.Response({"doc-0": 204, "doc-1": 500, "doc-2": 409}[doc_id])
        if request.url.path.endswith("/documents"):
            return httpx.Response(
                200, json={"items": [doc for doc in documents if doc["id"] in visible]}
            )
        return httpx.Response(200, content=b"synthetic")

    handler.side_effect = respond
    app = app_with_project()
    document_button(app).click().run()
    assert not app.checkbox
    button(app, "Выбрать").click().run()
    assert len(app.checkbox) == 3
    app.checkbox[0].check().run()
    assert any(item.value == "Выбрано: 1" for item in app.caption)
    button(app, "Выбрать все").click().run()
    assert all(item.value for item in app.checkbox)
    button(app, "Удалить выбранные").click().run()
    assert not deleted
    assert [
        item.label
        for item in app.button
        if item.label == "Отмена" or item.key == "confirm_bulk_delete"
    ] == [
        "Отмена",
        "Удалить",
    ]
    file_list = next(item for item in app.expander if item.label == "Список удаляемых документов")
    assert not file_list.proto.expanded
    assert [item.value for item in file_list.text] == [doc["filename"] for doc in documents]
    button(app, "Отмена").click().run()
    assert all(item.value for item in app.checkbox)
    assert not deleted
    button(app, "Удалить выбранные").click().run()
    assert app.button(key="confirm_bulk_delete").proto.shortcut.casefold() == "enter"
    app.button(key="confirm_bulk_delete").click().run()
    assert not app.exception
    assert deleted == ["doc-0", "doc-1", "doc-2"]
    assert any(item.value == "Удалено: 1; не подтверждено: 2" for item in app.caption)
    assert app.session_state["upload_notices"][-1]["text"] == "Файл удалён."
    project = app.session_state["projects"][app.session_state["selected_session"]]
    assert project.pending_deletes == {"doc-1": "synthetic-1.pdf", "doc-2": "synthetic-2.pdf"}
    assert project.selected_documents == {"doc-2"}
    app.run()
    assert deleted == ["doc-0", "doc-1", "doc-2"]
    assert len(app.checkbox) == 1 and app.checkbox[0].value
    button(app, "Закрыть прикреплённые документы").click().run()
    document_button(app).click().run()
    assert project.last_deletion is None
    assert project.pending_deletes == {"doc-1": "synthetic-1.pdf", "doc-2": "synthetic-2.pdf"}


def test_selection_is_project_scoped_and_refresh_keeps_only_remaining_documents(http):
    handler, requests = http
    documents = [{**DOC, "id": "one"}, {**DOC, "id": "two"}]
    handler.side_effect = lambda request: (
        httpx.Response(200, json={"items": documents})
        if request.url.path.endswith("/documents")
        else httpx.Response(200, content=b"synthetic")
    )
    app = app_with_project()
    first = app.session_state["selected_session"]
    document_button(app).click().run()
    button(app, "Выбрать").click().run()
    button(app, "Выбрать все").click().run()
    text_input(app, "Название ОП").set_value("Other")
    button(app, "Создать").click().run()
    second = app.session_state["selected_session"]
    assert not app.checkbox
    assert app.session_state["projects"][second].selected_documents == set()
    button(app, "Тестовый проект").click().run()
    assert app.session_state["projects"][first].selected_documents == {"one", "two"}
    documents.pop(0)
    button(app, "Обновить список").click().run()
    assert app.session_state["projects"][first].selected_documents == {"two"}
    assert len(app.checkbox) == 1 and app.checkbox[0].value
    button(app, "Отменить выбор").click().run()
    assert not app.checkbox
    assert not app.session_state["projects"][first].selected_documents


def test_bulk_delete_is_disabled_for_known_active_run(http):
    from ui.models import Run

    handler, requests = http
    handler.side_effect = lambda request: (
        httpx.Response(200, json={"items": [DOC]})
        if request.url.path.endswith("/documents")
        else httpx.Response(200, content=b"synthetic")
    )
    app = app_with_project()
    project = app.session_state["projects"][app.session_state["selected_session"]]
    project.run = Run(**RUN)
    document_button(app).click().run()
    button(app, "Выбрать").click().run()
    button(app, "Выбрать все").click().run()
    assert button(app, "Удалить выбранные").disabled
    assert any(item.value == "Дождитесь завершения запуска" for item in app.caption)
    assert not any(request.method == "DELETE" for request in requests)


def test_invert_selection_toggles_only_current_visible_documents(http):
    handler, requests = http
    documents = [{**DOC, "id": f"doc-{i}"} for i in range(3)]
    handler.side_effect = lambda request: (
        httpx.Response(200, json={"items": documents})
        if request.url.path.endswith("/documents")
        else httpx.Response(200, content=b"synthetic")
    )
    app = app_with_project()
    document_button(app).click().run()
    button(app, "Выбрать").click().run()
    app.checkbox[0].check().run()
    button(app, "Инвертировать выбор").click().run()
    assert [item.value for item in app.checkbox] == [False, True, True]
    button(app, "Инвертировать выбор").click().run()
    assert [item.value for item in app.checkbox] == [True, False, False]
    for label in ("Выбрать все", "Инвертировать выбор", "Отменить выбор", "Удалить выбранные"):
        assert button(app, label).proto.type == "tertiary"
        assert button(app, label).proto.help == label
    button(app, "Выбрать").click().run()
    assert not app.checkbox
    project = app.session_state["projects"][app.session_state["selected_session"]]
    assert not project.selection_mode and not project.selected_documents
    button(app, "Выбрать").click().run()
    assert len(app.checkbox) == 3 and all(not item.value for item in app.checkbox)


def test_successful_bulk_delete_exits_selection_and_results_hide_when_reopened(http):
    handler, requests = http
    documents = [{**DOC, "id": "a"}, {**DOC, "id": "b"}]

    def respond(request):
        if request.method == "DELETE":
            doc_id = request.url.path.rsplit("/", 1)[-1]
            documents[:] = [doc for doc in documents if doc["id"] != doc_id]
            return httpx.Response(204)
        if request.url.path.endswith("/documents"):
            return httpx.Response(200, json={"items": documents})
        return httpx.Response(200, content=b"synthetic")

    handler.side_effect = respond
    app = app_with_project()
    document_button(app).click().run()
    button(app, "Выбрать").click().run()
    button(app, "Выбрать все").click().run()
    button(app, "Удалить выбранные").click().run()
    app.button(key="confirm_bulk_delete").click().run()
    assert not app.exception and not app.checkbox
    project = app.session_state["projects"][app.session_state["selected_session"]]
    assert not project.selection_mode and not project.selected_documents
    [notice] = app.session_state["upload_notices"]
    assert notice["text"] == "Файлы удалены." and notice["duration"] == 5_000
    assert not any(item.label == "Результаты удаления" for item in app.expander)
    button(app, "Закрыть прикреплённые документы").click().run()
    document_button(app).click().run()
    assert project.last_deletion is None
    assert not any(item.label == "Результаты удаления" for item in app.expander)


def test_chat_timestamps_use_browser_timezone_and_separate_local_days(http, monkeypatch):
    app = app_with_project()
    session_id = app.session_state["selected_session"]
    project = app.session_state["projects"][session_id]
    project.messages = [
        Message(
            id=f"m-{index}",
            run_id="run-1",
            role="user" if index != 2 else "assistant",
            content=f"Запись {index}",
            sequence=index,
            created_at=timestamp,
        )
        for index, timestamp in enumerate(
            (
                "2026-11-28T07:55:00Z",
                "2026-11-28T08:00:00Z",
                "2026-11-28T08:01:00Z",
            )
        )
    ]
    project.run = Run(
        **{
            **RUN,
            "status": "waiting_for_input",
            "updated_at": "2026-11-28T08:02:00Z",
            "question": QUESTION,
        }
    )
    monkeypatch.setattr(st, "context", SimpleNamespace(timezone="America/Los_Angeles"))

    app.run()

    assert not app.exception
    assert [
        item.value
        for item in app.markdown
        if "chat-day-marker" in item.value or "Запись " in item.value
    ] == [
        '<div class="chat-day-marker">27.11.2026</div>',
        "Запись 0",
        '<div class="chat-day-marker">28.11.2026</div>',
        "Запись 1",
        "Запись 2",
    ]
    captions = [item.value for item in app.caption]
    assert all(value in captions for value in ("23:55", "00:00", "00:01", "00:02"))


def test_document_panel_shows_local_upload_date_and_time(http, monkeypatch):
    handler, _ = http
    handler.side_effect = lambda request: (
        httpx.Response(200, content=b"synthetic")
        if not request.url.path.endswith("/documents")
        else httpx.Response(200, json={"items": [DOC]})
    )
    app = app_with_project()
    monkeypatch.setattr(st, "context", SimpleNamespace(timezone="America/Los_Angeles"))

    document_button(app).click().run()

    assert not app.exception
    assert any("28.11.2026 02:00" in item.value for item in app.caption)


@pytest.mark.parametrize("timezone_name", [None, "Invalid/Browser-Zone"])
def test_chat_timestamps_fall_back_to_utc_without_valid_browser_timezone(
    http, monkeypatch, timezone_name
):
    app = app_with_project()
    project = app.session_state["projects"][app.session_state["selected_session"]]
    project.messages = [
        Message(
            id="m-utc",
            run_id="run-1",
            role="user",
            content="UTC timestamp",
            sequence=0,
            created_at="2026-11-28T00:30:00Z",
        )
    ]
    monkeypatch.setattr(st, "context", SimpleNamespace(timezone=timezone_name))

    app.run()

    assert not app.exception
    assert any("28.11.2026" in item.value for item in app.markdown)
    assert "00:30" in [item.value for item in app.caption]


def test_chat_timestamps_follow_daylight_saving_transition(http, monkeypatch):
    app = app_with_project()
    project = app.session_state["projects"][app.session_state["selected_session"]]
    project.messages = [
        Message(
            id=f"m-dst-{index}",
            run_id="run-1",
            role="user",
            content=f"Запись {index}",
            sequence=index,
            created_at=timestamp,
        )
        for index, timestamp in enumerate(("2026-03-08T06:59:00Z", "2026-03-08T07:01:00Z"))
    ]
    monkeypatch.setattr(st, "context", SimpleNamespace(timezone="America/New_York"))

    app.run()

    assert not app.exception
    assert [item.value for item in app.caption].count("01:59") == 1
    assert [item.value for item in app.caption].count("03:01") == 1
    assert sum("08.03.2026" in item.value for item in app.markdown) == 1


def test_open_versions_from_panel(http):
    handler, requests = http
    docs = [DOC, {**DOC, "id": "doc-2", "kind": "corrected_document", "derived_from": DOC["id"]}]

    def respond(request):
        if request.url.path.endswith(("/documents", "/versions")):
            return httpx.Response(200, json={"items": docs})
        if "/diff/" in request.url.path:
            return httpx.Response(
                200,
                json=[{"left_number": 1, "left": "before", "right_number": 1, "right": "after"}],
            )
        return httpx.Response(200, content=b"pdf")

    handler.side_effect = respond
    app = app_with_project()
    document_button(app).click().run()
    app.button(key="versions_doc-2").click().run()
    assert not app.exception
    assert [s.value for s in app.selectbox] == ["doc-1", "doc-2"]
    assert any("before" in item.proto.body for item in app.get("html"))
    assert all(request.method == "GET" for request in requests)


def test_progress_fragment_tracks_stage_without_workspace_requests(http, readers, monkeypatch):
    handler, requests = http
    handler.sessions["session"] = {"session_id": "session"}
    handler.snapshot = {"active_run": RUN, "messages": [MESSAGE]}
    app = app_with_project()
    (reader,) = readers
    reader.poll.return_value = make_stage_event("queued"), False
    app.run()
    assert any(item.value == "В очереди…" for item in app.caption)

    handler.snapshot["active_run"] = {**RUN, "status": "running"}
    refresh_workspace_fragment(app, monkeypatch)
    handler.session_requests.clear()
    for current in (0, 7):
        stage = make_stage_event("check_llm", current=current, total=24)
        reader.poll.return_value = stage, False
        refresh_fragment(app, monkeypatch, "run_progress")
        assert not app.exception
        assert [item.value for item in app.caption] == [stage.label]
        assert app.get("progress")[0].proto.value == int(100 * current / 24)

    reader.poll.return_value = make_stage_event("review"), False
    refresh_fragment(app, monkeypatch, "run_progress")
    assert not app.get("progress")
    assert app.caption[0].value == "Перепроверяю найденные нарушения…"
    assert not handler.session_requests and not requests
    assert readers == [reader]
    app.run()
    assert [message.content for message in app.session_state["projects"]["session"].messages] == [
        MESSAGE["content"]
    ]
    assert app.button(key="cancel_run-1")


def test_progress_project_switch_replacement_and_browser_isolation(http, readers, monkeypatch):
    handler, _ = http
    handler.sessions.update(session={"session_id": "session"}, other={"session_id": "other"})
    handler.snapshot = {"active_run": {**RUN, "status": "running"}}
    app = AppTest.from_file(APP_FILE)
    app.query_params["session_id"] = "session"
    app.run()
    first = readers[0]
    other_browser = AppTest.from_file(APP_FILE)
    other_browser.query_params["session_id"] = "session"
    other_browser.run()
    assert readers[1] is not first and readers[1].key == first.key
    first.poll.return_value = make_stage_event("report"), False
    app.button(key="select_other").click().run()
    first.close.assert_called_once()
    assert readers[-1].key == ("other", "run-1")
    assert not any(item.value == "Формирую итоговый протокол…" for item in app.caption)
    app.button(key="select_session").click().run()
    readers[2].close.assert_called_once()
    assert readers[3].key == first.key
    handler.snapshot["active_run"] = {**RUN, "run_id": "next"}
    refresh_workspace_fragment(app, monkeypatch)
    readers[3].close.assert_called_once()
    assert readers[4].key == ("session", "next")
    readers[1].close.assert_not_called()


def test_progress_waiting_loads_question_then_resubscribes_on_reply(http, readers, monkeypatch):
    handler, requests = http
    handler.sessions["session"] = {"session_id": "session"}
    handler.snapshot = {"active_run": {**RUN, "status": "running"}}
    app = app_with_project()
    first = readers[0]
    handler.snapshot = SNAPSHOT
    first.poll.return_value = None, True
    refresh_fragment(app, monkeypatch, "run_progress")
    first.close.assert_called_once()
    assert app.session_state["run_progress"] is None
    handler.snapshot = {"active_run": RUN}
    handler.return_value = httpx.Response(202, json=RUN)
    app.button(key="option_q-1_0").click().run()
    assert not app.exception
    assert requests[-1].url.path.endswith("/reply")
    assert len(readers) == 2 and readers[1].key == first.key
    assert any(item.value == "В очереди…" for item in app.caption)


def test_progress_question_already_answered_in_another_tab(http, readers, monkeypatch):
    handler, _ = http
    handler.sessions["session"] = {"session_id": "session"}
    handler.snapshot = {"active_run": {**RUN, "status": "running"}}
    app = app_with_project()
    readers[0].poll.return_value = None, True
    handler.snapshot = {"active_run": RUN}
    refresh_fragment(app, monkeypatch, "run_progress")
    assert not app.exception
    assert len(readers) == 2 and readers[1].key == readers[0].key
    assert app.session_state["run_progress"] is readers[1]


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_progress_terminal_uses_saved_conversation(http, readers, monkeypatch, status):
    handler, _ = http
    handler.sessions["session"] = {"session_id": "session"}
    handler.snapshot = {"active_run": {**RUN, "status": "running"}}
    app = app_with_project()
    handler.session_requests.clear()
    handler.snapshot = {
        **SNAPSHOT,
        "active_run": None,
        "last_run": {**RUN, "status": status, "error_message": "Ошибка проверки"},
        "documents": [{**DOC, "run_id": RUN["run_id"], "kind": "check_protocol"}],
    }
    readers[0].poll.return_value = None, True
    refresh_fragment(app, monkeypatch, "run_progress")
    assert not app.exception
    assert len(handler.session_requests) == 1
    readers[0].close.assert_called_once()
    assert app.session_state["run_progress"] is None
    assert app.chat_message[-1].markdown[0].value == SNAPSHOT["messages"][-1]["content"]
    assert app.get("download_button")[0].proto.label == f"Протокол: {DOC['filename']}"
    if status == "failed":
        assert app.error[0].value == "Ошибка проверки"
    elif status == "cancelled":
        assert any(item.value == "Запрос остановлен." for item in app.caption)


@pytest.fixture
def controlled_stream(monkeypatch, unavailable_stream):
    """Drive the real Subscription from a synthetic, cancellable event source."""
    import api_client

    connections = []
    started = Event()
    resumed = Event()
    finish = asyncio.Event()

    async def events(self, session_id, run_id):
        connections.append(asyncio.get_running_loop())
        if len(connections) == 1:
            yield make_stage_event("ingest")
            started.set()
            await finish.wait()
            yield make_terminal_event("waiting_for_input")
        else:
            yield make_stage_event("report")
            resumed.set()
            await asyncio.Event().wait()

    def end_first(reader):
        connections[0].call_soon_threadsafe(finish.set)
        reader._thread.join(3)
        assert not reader._thread.is_alive()

    monkeypatch.setattr(api_client.APIClient, "run_events", events)
    return SimpleNamespace(
        connections=connections, started=started, resumed=resumed, end_first=end_first
    )


@pytest.mark.parametrize("stored", [False, True])
def test_rerun_interrupting_progress_storage_starts_one_reader(
    http, controlled_stream, monkeypatch, stored
):
    handler, _ = http
    handler.sessions["session"] = {"session_id": "session"}
    handler.snapshot = {"active_run": RUN}
    original = SafeSessionState.__setitem__
    interrupted = []

    def interrupt(state, key, value):
        if key == "run_progress" and value is not None and not interrupted:
            interrupted.append(value)
            if stored:
                original(state, key, value)
            assert value._thread.ident is None
            st.rerun()
        original(state, key, value)

    monkeypatch.setattr(SafeSessionState, "__setitem__", interrupt)
    app = app_with_project()
    assert not app.exception
    reader = app.session_state["run_progress"]
    try:
        assert controlled_stream.started.wait(3)
        assert (reader is interrupted[0]) == stored
        app.run()
        assert not app.exception
        assert app.session_state["run_progress"] is reader
        assert len(controlled_stream.connections) == 1
    finally:
        reader.close()
        reader._thread.join(3)
    assert not reader._thread.is_alive()


@pytest.mark.parametrize("snapshot", ["already_resumed", "stale", "failed"])
def test_same_run_resume_after_reader_exit(http, controlled_stream, monkeypatch, snapshot):
    handler, _ = http
    handler.sessions["session"] = {"session_id": "session"}
    initial = {**RUN, "status": "running", "updated_at": "2026-12-01T10:00:00Z"}
    resumed = {**initial, "updated_at": "2026-12-01T10:01:00Z"}
    handler.snapshot = {"active_run": initial}
    app = app_with_project()
    first = app.session_state["run_progress"]
    try:
        assert controlled_stream.started.wait(3)
        controlled_stream.end_first(first)
        if snapshot == "already_resumed":
            # Workspace applies the new run before the progress fragment consumes the terminal.
            handler.snapshot = {"active_run": resumed}
            refresh_workspace_fragment(app, monkeypatch)
        else:
            if snapshot == "failed":
                handler.session_error["GET", f"{SESSIONS}/session"] = httpx.Response(503)
            refresh_fragment(app, monkeypatch, "run_progress")
            assert not app.exception and first.closed
            assert app.session_state["run_progress"] is None
            app.run()
            refresh_workspace_fragment(app, monkeypatch)
            assert not app.exception and len(controlled_stream.connections) == 1
            handler.session_error.clear()
            handler.snapshot = {"active_run": resumed}
            refresh_workspace_fragment(app, monkeypatch)

        assert not app.exception and first.closed
        second = app.session_state["run_progress"]
        assert second is not first and second.key == first.key
        assert controlled_stream.resumed.wait(3)
        refresh_fragment(app, monkeypatch, "run_progress")
        assert app.caption[0].value == make_stage_event("report").label
        assert len(controlled_stream.connections) == 2
    finally:
        reader = app.session_state["run_progress"]
        if reader is not None:
            reader.close()
            reader._thread.join(3)
            assert not reader._thread.is_alive()
