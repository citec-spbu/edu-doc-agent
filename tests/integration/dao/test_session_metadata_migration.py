"""Новые nullable-поля сессий: legacy данные и реальный Alembic round-trip."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy import inspect, text

from tests.integration.dao.support import Database

pytestmark = pytest.mark.integration
PREVIOUS = "a9b7ee027110"
REVISION = "6ded79fc91c6"
CREATED = datetime(2026, 10, 1, 10, tzinfo=UTC)
UPDATED = datetime(2026, 10, 2, 11, tzinfo=UTC)
RUN_ID = UUID(int=501)
DOC_ID = UUID(int=502)
MESSAGE_ID = UUID(int=503)


def test_session_metadata_upgrade_downgrade_reapply_preserves_legacy_data(database: Database):
    database.migrate(PREVIOUS)
    with database.engine.begin() as db:
        for identifier, status in (("legacy-active", "active"), ("legacy-archived", "archived")):
            db.execute(
                text(
                    "INSERT INTO sessions (id,status,created_at,updated_at) "
                    "VALUES (:id,:status,:c,:u)"
                ),
                {"id": identifier, "status": status, "c": CREATED, "u": UPDATED},
            )
        db.execute(
            text(
                "INSERT INTO runs (id,session_id,status,input_message,created_at,updated_at) "
                "VALUES (:id,'legacy-active','completed','Synthetic request',:c,:u)"
            ),
            {"id": RUN_ID, "c": CREATED, "u": UPDATED},
        )
        db.execute(
            text(
                "INSERT INTO documents (id,session_id,run_id,kind,filename,content_type,size_bytes,"
                "storage_key,created_at) VALUES (:id,'legacy-active',:run,'check_protocol',"
                "'synthetic.pdf','application/pdf',12,'synthetic/migration',:c)"
            ),
            {"id": DOC_ID, "run": RUN_ID, "c": CREATED},
        )
        db.execute(
            text(
                "INSERT INTO messages (id,session_id,run_id,role,content,sequence,created_at) "
                "VALUES (:id,'legacy-active',:run,'assistant','Synthetic answer',0,:c)"
            ),
            {"id": MESSAGE_ID, "run": RUN_ID, "c": CREATED},
        )
        # Динамически сохраняется только состав ПРЕЖНИХ таблиц; ожидания новых полей ниже явные.
        preserved = {
            table: db.execute(text(f"SELECT * FROM {table} ORDER BY id")).all()
            for table in ("runs", "messages", "documents")
        }
    legacy = [
        ("legacy-active", "active", CREATED, UPDATED),
        ("legacy-archived", "archived", CREATED, UPDATED),
    ]
    for _ in range(2):
        database.migrate(REVISION)
        columns = {
            column["name"]: column for column in inspect(database.engine).get_columns("sessions")
        }
        for name in ("title", "description"):
            assert columns[name]["nullable"] is True
            assert columns[name]["default"] is None
        assert columns["title"]["type"].length == 255
        with database.engine.begin() as db:
            assert db.execute(text("SELECT title,description FROM sessions ORDER BY id")).all() == [
                (None, None),
                (None, None),
            ]
            assert (
                db.execute(
                    text("SELECT id,status,created_at,updated_at FROM sessions ORDER BY id")
                ).all()
                == legacy
            )
            db.execute(text("INSERT INTO sessions (id,status) VALUES ('new-default','active')"))
            assert db.execute(
                text("SELECT title,description FROM sessions WHERE id='new-default'")
            ).one() == (None, None)
            db.execute(
                text(
                    "UPDATE sessions SET title=:title,description=:description "
                    "WHERE id='legacy-active'"
                ),
                {"title": "я" * 255, "description": "Синтетическое описание\n" * 100},
            )
            assert db.execute(
                text("SELECT title,description FROM sessions WHERE id='legacy-active'")
            ).one() == (
                "я" * 255,
                "Синтетическое описание\n" * 100,
            )
            db.execute(text("DELETE FROM sessions WHERE id='new-default'"))
        result = database.alembic("downgrade", PREVIOUS)
        assert result.returncode == 0, result.stdout + result.stderr
        assert {"title", "description"}.isdisjoint(
            column["name"] for column in inspect(database.engine).get_columns("sessions")
        )
        with database.engine.connect() as db:
            assert (
                db.execute(
                    text("SELECT id,status,created_at,updated_at FROM sessions ORDER BY id")
                ).all()
                == legacy
            )
            for table, expected in preserved.items():
                assert db.execute(text(f"SELECT * FROM {table} ORDER BY id")).all() == expected
    database.migrate(REVISION)
    with database.engine.connect() as db:
        assert db.execute(text("SELECT title,description FROM sessions ORDER BY id")).all() == [
            (None, None),
            (None, None),
        ]
