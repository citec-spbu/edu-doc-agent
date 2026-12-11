"""HTTP-контракт Sessions API; SQL проверяется отдельными PG-интеграциями."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from edu_doc_agent.api.dependencies import get_arq_pool, get_session_run_dao
from edu_doc_agent.api.router import router
from edu_doc_agent.dao.chat_state import SessionUnavailableError
from edu_doc_agent.dao.models import Session
from edu_doc_agent.dao.repositories import (
    ActiveRunConflictError,
    SessionAlreadyExistsError,
    SessionRunDAO,
)

STAMP = datetime(2026, 11, 20, 12, tzinfo=UTC)
BASE = "/api/v1/sessions"


@pytest.fixture
def http_contract():
    dao = AsyncMock(spec=SessionRunDAO)
    dao.create_session.return_value = Session(
        id="server-id",
        status="active",
        pinned=False,
        title=None,
        description=None,
        created_at=STAMP,
        updated_at=STAMP,
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_run_dao] = lambda: dao

    def unavailable_redis():
        pytest.fail("Sessions API must not request Redis")

    app.dependency_overrides[get_arq_pool] = unavailable_redis
    with TestClient(app) as client:
        yield client, dao


def test_create_without_body(http_contract):
    client, dao = http_contract
    response = client.post(BASE)
    assert response.status_code == 201
    assert response.json() == {
        "session_id": "server-id",
        "status": "active",
        "pinned": False,
        "title": None,
        "description": None,
        "created_at": "2026-11-20T12:00:00Z",
        "updated_at": "2026-11-20T12:00:00Z",
    }
    dao.create_session.assert_awaited_once_with(session_id=None, title=None, description=None)


def test_create_explicit_id_normalizes_metadata_and_maps_conflict(http_contract):
    client, dao = http_contract
    payload = {"session_id": "project-58", "title": "  Проект  ", "description": "  Описание  "}
    assert client.post(BASE, json=payload).status_code == 201
    dao.create_session.assert_awaited_once_with(
        session_id="project-58",
        title="Проект",
        description="Описание",
    )
    dao.create_session.side_effect = SessionAlreadyExistsError("project-58")
    assert client.post(BASE, json=payload).status_code == 409


@pytest.mark.parametrize(
    "payload, forwarded",
    [
        ({"title": "  Новый  "}, {"title": "Новый"}),
        ({"description": "  Новое  "}, {"description": "Новое"}),
        ({"title": None}, {"title": None}),
        ({"description": None}, {"description": None}),
        ({"description": "  "}, {"description": None}),
        ({"title": "я" * 255}, {"title": "я" * 255}),
        ({"pinned": True}, {"pinned": True}),
        ({"pinned": False}, {"pinned": False}),
        ({}, {}),
    ],
)
def test_patch_forwards_only_present_fields(http_contract, payload, forwarded):
    client, dao = http_contract
    dao.update_session.return_value = dao.create_session.return_value
    assert client.patch(f"{BASE}/project-58", json=payload).status_code == 200
    dao.update_session.assert_awaited_once_with("project-58", **forwarded)


@pytest.mark.parametrize(
    "payload",
    [
        {"title": ""},
        {"title": " \t "},
        {"title": "я" * 256},
        {"title": "bad\x00title"},
        {"description": "bad\x00description"},
        {"pinned": None},
    ],
)
def test_invalid_patch_does_not_reach_dao(http_contract, payload):
    client, dao = http_contract
    assert client.patch(f"{BASE}/project-58", json=payload).status_code == 422
    dao.update_session.assert_not_awaited()


@pytest.mark.parametrize("payload", [{"title": "я" * 256}, {"session_id": " bad "}])
def test_invalid_creation_does_not_reach_dao(http_contract, payload):
    client, dao = http_contract
    assert client.post(BASE, json=payload).status_code == 422
    dao.create_session.assert_not_awaited()


def test_missing_patch_and_snapshot(http_contract):
    client, dao = http_contract
    dao.update_session.return_value = None
    dao.get_session_snapshot.return_value = None
    assert client.patch(f"{BASE}/missing", json={"title": "Title"}).status_code == 404
    assert client.get(f"{BASE}/missing").status_code == 404
    dao.get_session_snapshot.assert_awaited_once_with("missing")


def test_restore_returns_active_metadata_without_redis(http_contract):
    client, dao = http_contract
    dao.restore_session.return_value = dao.create_session.return_value

    response = client.post(f"{BASE}/server-id/restore")

    assert response.status_code == 200
    assert response.json()["status"] == "active" and response.json()["pinned"] is False
    dao.restore_session.assert_awaited_once_with("server-id")


@pytest.mark.parametrize(
    "error, status",
    [(SessionUnavailableError("server-id"), 404), (ActiveRunConflictError("server-id"), 409)],
)
def test_restore_reports_unavailable_chat_or_active_run(http_contract, error, status):
    client, dao = http_contract
    dao.restore_session.side_effect = error
    assert client.post(f"{BASE}/server-id/restore").status_code == status


@pytest.mark.parametrize(
    "query, expected",
    [
        ("", {"status": "active", "limit": 50, "offset": 0}),
        ("?status=archived&limit=1&offset=2", {"status": "archived", "limit": 1, "offset": 2}),
        ("?status=all&limit=200", {"status": None, "limit": 200, "offset": 0}),
    ],
)
def test_listing_query_contract_without_redis(http_contract, query, expected):
    client, dao = http_contract
    dao.list_sessions.return_value = []
    response = client.get(BASE + query)
    assert response.status_code == 200
    assert response.json() == {"items": []}
    dao.list_sessions.assert_awaited_once_with(**expected)


@pytest.mark.parametrize("query", ["?limit=0", "?limit=201", "?offset=-1", "?status=unknown"])
def test_invalid_listing_query(http_contract, query):
    client, dao = http_contract
    assert client.get(BASE + query).status_code == 422
    dao.list_sessions.assert_not_awaited()
