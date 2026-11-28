"""Применение, откат и атомарный отказ корректирующей миграции."""

from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import insert, inspect, select, text, update
from sqlalchemy.exc import IntegrityError

from edu_doc_agent.dao.models import Base, Run, Session
from tests.integration.dao.support import (
    ACTIVE_INDEX,
    INITIAL_REVISION,
    TERMINAL_STATUSES,
    Database,
    assert_pg_error,
    head_revision,
)

pytestmark = pytest.mark.integration
COUNTER_CHECK = "ck_runs_reconcile_attempts_nonnegative"


def test_registration_origin_migration_backfill_defaults_and_round_trip(database: Database) -> None:
    previous = "edd8a4ac3a60"
    database.migrate(previous)
    source_id, child_id, standalone_id = uuid4(), uuid4(), uuid4()
    with database.engine.begin() as connection:
        connection.execute(text("INSERT INTO sessions (id, status) VALUES ('origin', 'active')"))
        for identifier, key, source in (
            (source_id, "synthetic/source", None),
            (child_id, "synthetic/child", source_id),
            (standalone_id, "synthetic/standalone", None),
        ):
            connection.execute(
                text(
                    "INSERT INTO documents (id, session_id, filename, content_type, size_bytes, "
                    "storage_key, derived_from) VALUES "
                    "(:id, 'origin', 'synthetic.pdf', 'application/pdf', 12, :key, :source)"
                ),
                {"id": identifier, "key": key, "source": source},
            )
        columns = list(connection.execute(text("SELECT * FROM documents")).keys())
        before = connection.execute(text("SELECT * FROM documents ORDER BY storage_key")).all()

    for _ in range(2):
        database.migrate("a9b7ee027110")
        inspector = inspect(database.engine)
        origin_column = next(
            c
            for c in inspector.get_columns("documents")
            if c["name"] == "registration_derived_from"
        )
        assert origin_column["nullable"] is True
        assert origin_column["default"] is None
        assert all(
            "registration_derived_from" not in fk["constrained_columns"]
            for fk in inspector.get_foreign_keys("documents")
        )
        with database.engine.begin() as connection:
            assert connection.execute(
                text("SELECT id, registration_derived_from FROM documents ORDER BY storage_key")
            ).all() == [(child_id, source_id), (source_id, None), (standalone_id, None)]
            assert (
                connection.execute(
                    text(f"SELECT {', '.join(columns)} FROM documents ORDER BY storage_key")
                ).all()
                == before
            )
            # PostgreSQL обнуляет только живую FK. Откат сохраняет данные для round-trip.
            savepoint = connection.begin_nested()
            connection.execute(text("DELETE FROM documents WHERE id = :id"), {"id": source_id})
            assert connection.execute(
                text(
                    "SELECT derived_from, registration_derived_from FROM documents WHERE id = :id"
                ),
                {"id": child_id},
            ).one() == (None, source_id)
            savepoint.rollback()
            # У новой строки без аргумента происхождение NULL; произвольный UUID не требует FK.
            connection.execute(
                text(
                    "INSERT INTO documents (id, session_id, filename, content_type, size_bytes, "
                    "storage_key) VALUES (:id, 'origin', 'new.pdf', 'application/pdf', 12, 'new')"
                ),
                {"id": uuid4()},
            )
            assert connection.execute(
                text("SELECT registration_derived_from FROM documents WHERE storage_key = 'new'")
            ).one() == (None,)
            unknown_source = uuid4()
            connection.execute(
                text(
                    "UPDATE documents SET registration_derived_from = :source "
                    "WHERE storage_key = 'new'"
                ),
                {"source": unknown_source},
            )
            assert (
                connection.scalar(
                    text(
                        "SELECT registration_derived_from FROM documents WHERE storage_key = 'new'"
                    )
                )
                == unknown_source
            )
            connection.execute(text("DELETE FROM documents WHERE storage_key = 'new'"))
        result = database.alembic("downgrade", previous)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "registration_derived_from" not in {
            c["name"] for c in inspect(database.engine).get_columns("documents")
        }
        with database.engine.connect() as connection:
            assert (
                connection.execute(text("SELECT * FROM documents ORDER BY storage_key")).all()
                == before
            )
    database.migrate("a9b7ee027110")
    with database.engine.connect() as connection:
        assert (
            connection.scalar(
                text("SELECT registration_derived_from FROM documents WHERE id = :id"),
                {"id": child_id},
            )
            == source_id
        )


def test_document_deletion_migration_defaults_constraints_and_retention(database: Database) -> None:
    database.migrate("a9b7ee027110")
    identifier = uuid4()
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO document_deletions (storage_key, document_id) "
                "VALUES ('synthetic/deleted', :id)"
            ),
            {"id": identifier},
        )
        row = connection.execute(text("SELECT * FROM document_deletions")).mappings().one()
        assert row["storage_key"] == "synthetic/deleted"
        assert row["document_id"] == identifier
        assert row["accepted_at"] is not None and row["accepted_at"].tzinfo is not None
    invalid = [
        ("'synthetic/deleted', :new_id, now()", "23505", "document_deletions_pkey"),
        ("'another', :id, now()", "23505", "document_deletions_document_id_key"),
        ("NULL, :new_id, now()", "23502", None),
        ("'another', NULL, now()", "23502", None),
        ("'another', :new_id, NULL", "23502", None),
    ]
    for values, code, constraint in invalid:
        with pytest.raises(IntegrityError) as error, database.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO document_deletions (storage_key, document_id, accepted_at) "
                    f"VALUES ({values})"
                ),
                {"id": identifier, "new_id": uuid4()},
            )
        assert_pg_error(error.value, code, constraint)
    # Свидетельству не нужна активная строка или живые родители.
    seed_dialog_rows(database)
    with database.engine.begin() as connection:
        connection.execute(text("DELETE FROM sessions"))
        assert connection.scalar(text("SELECT count(*) FROM documents")) == 0
        assert connection.scalar(text("SELECT count(*) FROM document_deletions")) == 1


def test_document_deletion_migration_backfills_pending_and_round_trips(database: Database) -> None:
    previous = "edd8a4ac3a60"
    database.migrate(previous)
    identifiers = [uuid4(), uuid4()]
    with database.engine.begin() as connection:
        connection.execute(text("INSERT INTO sessions (id, status) VALUES ('legacy', 'active')"))
        for identifier, key, pending in zip(
            identifiers, ("synthetic/available", "synthetic/pending"), (False, True), strict=True
        ):
            connection.execute(
                text(
                    "INSERT INTO documents (id, session_id, filename, content_type, size_bytes, "
                    "storage_key, deletion_pending) VALUES "
                    "(:id, 'legacy', 'legacy.pdf', 'application/pdf', 12, :key, :pending)"
                ),
                {"id": identifier, "key": key, "pending": pending},
            )
        columns = list(connection.execute(text("SELECT * FROM documents")).keys())
        before = connection.execute(text("SELECT * FROM documents ORDER BY storage_key")).all()

    for _ in range(2):
        database.migrate("a9b7ee027110")
        with database.engine.begin() as connection:
            assert connection.execute(
                text("SELECT storage_key, document_id FROM document_deletions")
            ).all() == [("synthetic/pending", identifiers[1])]
            assert (
                connection.scalar(text("SELECT accepted_at IS NOT NULL FROM document_deletions"))
                is True
            )
            assert (
                connection.execute(
                    text(f"SELECT {', '.join(columns)} FROM documents ORDER BY storage_key")
                ).all()
                == before
            )
            connection.execute(
                text(
                    "INSERT INTO document_deletions (storage_key, document_id) "
                    "VALUES ('synthetic/already-cleaned', :id)"
                ),
                {"id": uuid4()},
            )
        result = database.alembic("downgrade", previous)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "document_deletions" not in inspect(database.engine).get_table_names()
        with database.engine.connect() as connection:
            assert connection.execute(
                text("SELECT * FROM documents ORDER BY storage_key")
            ).all() == (before)
    database.migrate("a9b7ee027110")
    with database.engine.connect() as connection:
        assert connection.execute(
            text("SELECT storage_key, document_id FROM document_deletions")
        ).all() == [("synthetic/pending", identifiers[1])]


def seed_dialog_rows(database: Database) -> tuple:
    """SQL намеренно не использует ORM/defaults: проверяется сама миграция."""
    run_id, doc_id, message_id = uuid4(), uuid4(), uuid4()
    with database.engine.begin() as connection:
        connection.execute(text("INSERT INTO sessions (id, status) VALUES ('dialog', 'active')"))
        connection.execute(
            text("INSERT INTO runs (id, session_id, status) VALUES (:id, 'dialog', 'completed')"),
            {"id": run_id},
        )
        connection.execute(
            text(
                "INSERT INTO documents (id, session_id, filename, content_type, size_bytes, "
                "storage_key, run_id) VALUES (:id, 'dialog', 'protocol.md', 'text/markdown', "
                "12, 'synthetic/protocol', :run)"
            ),
            {"id": doc_id, "run": run_id},
        )
        connection.execute(
            text(
                "INSERT INTO messages (id, session_id, run_id, role, content, sequence) "
                "VALUES (:id, 'dialog', :run, 'user', 'Синтетический запрос', 0)"
            ),
            {"id": message_id, "run": run_id},
        )
    return run_id, doc_id, message_id


@pytest.mark.parametrize(
    ("statement", "code", "constraint"),
    [
        ("UPDATE runs SET action = 'resume'", "23514", "ck_runs_action"),
        ("UPDATE runs SET resume_seq = -1", "23514", "ck_runs_resume_seq_nonnegative"),
        ("UPDATE documents SET kind = 'report'", "23514", "ck_documents_kind"),
        ("UPDATE messages SET role = 'system'", "23514", "ck_messages_role"),
        ("UPDATE messages SET sequence = -1", "23514", "ck_messages_sequence_nonnegative"),
        ("UPDATE runs SET resume_seq = NULL", "23502", None),
        ("UPDATE runs SET input_message = NULL", "23502", None),
        ("UPDATE documents SET kind = NULL", "23502", None),
        ("UPDATE messages SET created_at = NULL", "23502", None),
        (
            "UPDATE messages SET run_id = '00000000-0000-0000-0000-000000000001'",
            "23503",
            "messages_run_id_fkey",
        ),
        ("UPDATE messages SET session_id = 'missing'", "23503", "messages_session_id_fkey"),
        (
            "UPDATE documents SET run_id = '00000000-0000-0000-0000-000000000001'",
            "23503",
            "fk_documents_run_id_runs",
        ),
    ],
)
def test_dialog_migration_enforces_database_guards(database, statement, code, constraint) -> None:
    database.migrate("a9b7ee027110")
    seed_dialog_rows(database)
    with pytest.raises(IntegrityError) as error, database.engine.begin() as connection:
        connection.execute(text(statement))
    assert_pg_error(error.value, code, constraint)


def test_dialog_migration_defaults_unique_and_valid_values(database: Database) -> None:
    database.migrate("a9b7ee027110")
    run_id, _, _ = seed_dialog_rows(database)
    with database.engine.begin() as connection:
        assert connection.execute(
            text(
                "SELECT input_message, action, pending_question, error_message, resume_seq "
                "FROM runs"
            )
        ).one() == ("", None, None, None, 0)
        assert connection.execute(text("SELECT kind, derived_from FROM documents")).one() == (
            "input",
            None,
        )
        assert connection.scalar(text("SELECT created_at IS NOT NULL FROM messages")) is True
        for action in ("check", "generate", "qa", None):
            connection.execute(text("UPDATE runs SET action = :action"), {"action": action})
            assert connection.scalar(text("SELECT action FROM runs")) == action
        for kind in ("input", "check_protocol", "corrected_document"):
            connection.execute(text("UPDATE documents SET kind = :kind"), {"kind": kind})
            assert connection.scalar(text("SELECT kind FROM documents")) == kind
        for role, sequence in (("assistant", 0), ("user", 1)):
            connection.execute(
                text(
                    "INSERT INTO messages (id, session_id, run_id, role, content, sequence) "
                    "VALUES (:id, 'dialog', :run, :role, 'synthetic', :seq)"
                ),
                {"id": uuid4(), "run": run_id, "role": role, "seq": sequence},
            )
        another_run = uuid4()
        connection.execute(
            text("INSERT INTO runs (id, session_id, status) VALUES (:id, 'dialog', 'completed')"),
            {"id": another_run},
        )
        connection.execute(
            text(
                "INSERT INTO messages (id, session_id, run_id, role, content, sequence) "
                "VALUES (:id, 'dialog', :run, 'user', 'another run', 0)"
            ),
            {"id": uuid4(), "run": another_run},
        )
    with pytest.raises(IntegrityError) as error, database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO messages (id, session_id, run_id, role, content, sequence) "
                "VALUES (:id, 'dialog', :run, 'user', 'duplicate', 0)"
            ),
            {"id": uuid4(), "run": run_id},
        )
    assert_pg_error(error.value, "23505", "uq_messages_run_role_sequence")


@pytest.mark.parametrize("parent", ["runs", "sessions"])
def test_dialog_migration_foreign_key_delete_behavior(database, parent) -> None:
    database.migrate("a9b7ee027110")
    seed_dialog_rows(database)
    with database.engine.begin() as connection:
        connection.execute(text(f"DELETE FROM {parent}"))
        assert connection.scalar(text("SELECT count(*) FROM messages")) == 0
        assert connection.scalar(text("SELECT count(*) FROM runs")) == 0
        if parent == "runs":
            assert connection.execute(text("SELECT run_id FROM documents")).one() == (None,)
            assert connection.scalar(text("SELECT count(*) FROM sessions")) == 1
        else:
            assert connection.scalar(text("SELECT count(*) FROM documents")) == 0


def test_dialog_upgrade_preserves_documents_and_round_trips_previous_revision(database) -> None:
    previous = "edd8a4ac3a60"
    database.migrate(previous)
    run_id, source_id, derived_id = uuid4(), uuid4(), uuid4()
    with database.engine.begin() as connection:
        connection.execute(text("INSERT INTO sessions (id, status) VALUES ('legacy', 'active')"))
        connection.execute(
            text(
                "INSERT INTO runs (id, session_id, status, reconcile_attempts, reconcile_pending) "
                "VALUES (:id, 'legacy', 'completed', 2, true)"
            ),
            {"id": run_id},
        )
        for identifier, key, derived in (
            (source_id, "synthetic/source", None),
            (derived_id, "synthetic/derived", source_id),
        ):
            connection.execute(
                text(
                    "INSERT INTO documents (id, session_id, filename, content_type, size_bytes, "
                    "storage_key, derived_from, doc_type, deletion_pending) VALUES "
                    "(:id, 'legacy', 'old.docx', 'application/octet-stream', 42, :key, :derived, "
                    "'rpd', true)"
                ),
                {"id": identifier, "key": key, "derived": derived},
            )
    with database.engine.connect() as connection:
        # Снимки всех прежних полей, независимо от актуальной ORM.
        run_columns = list(connection.execute(text("SELECT * FROM runs")).keys())
        doc_columns = list(connection.execute(text("SELECT * FROM documents")).keys())

    def snapshot():
        with database.engine.connect() as connection:
            return (
                connection.execute(text("SELECT * FROM sessions ORDER BY id")).all(),
                connection.execute(
                    text(f"SELECT {', '.join(run_columns)} FROM runs ORDER BY id")
                ).all(),
                connection.execute(
                    text(f"SELECT {', '.join(doc_columns)} FROM documents ORDER BY id")
                ).all(),
            )

    before = snapshot()
    for _ in range(2):
        database.migrate("a9b7ee027110")
        assert revision(database) == "a9b7ee027110"
        assert snapshot() == before
        with database.engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT input_message, action, pending_question, error_message, resume_seq "
                    "FROM runs"
                )
            ).one() == ("", None, None, None, 0)
            assert connection.execute(
                text("SELECT kind, run_id FROM documents ORDER BY id")
            ).all() == [("input", None), ("input", None)]
        # Проверяем также удаление новых объектов/полей, содержащих данные.
        with database.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO messages (id, session_id, run_id, role, content, sequence) "
                    "VALUES (:id, 'legacy', :run, 'assistant', 'synthetic reply', 0)"
                ),
                {"id": uuid4(), "run": run_id},
            )
            connection.execute(text("UPDATE runs SET action = 'check', resume_seq = 1"))
        result = database.alembic("downgrade", previous)
        assert result.returncode == 0, result.stdout + result.stderr
        assert revision(database) == previous
        assert snapshot() == before
        inspector = inspect(database.engine)
        assert "messages" not in inspector.get_table_names()
        assert {c["name"] for c in inspector.get_columns("runs")} == set(run_columns)
        assert {c["name"] for c in inspector.get_columns("documents")} == set(doc_columns)
    database.migrate("a9b7ee027110")
    assert snapshot() == before


_INITIAL_RUN_COLUMNS = (
    "id",
    "session_id",
    "status",
    "last_heartbeat_at",
    "reconcile_attempts",
    "created_at",
    "updated_at",
)
_INITIAL_SESSION_COLUMNS = ("id", "status", "created_at", "updated_at")


def rows(database: Database) -> tuple[list, list]:
    with database.engine.connect() as connection:
        return (
            connection.execute(
                select(*(Session.__table__.c[name] for name in _INITIAL_SESSION_COLUMNS)).order_by(
                    Session.id
                )
            ).all(),
            connection.execute(
                select(*(Run.__table__.c[name] for name in _INITIAL_RUN_COLUMNS)).order_by(Run.id)
            ).all(),
        )


def revision(database: Database) -> str:
    with database.engine.connect() as connection:
        return connection.scalar(text("SELECT version_num FROM alembic_version"))


def test_upgrade_preserves_existing_valid_data_and_adds_guards(database: Database) -> None:
    database.migrate(INITIAL_REVISION)
    with database.engine.begin() as connection:
        connection.execute(insert(Session).values(id="session", status="active"))
        connection.execute(
            insert(Run),
            [
                {"id": uuid4(), "session_id": "session", "status": status, "reconcile_attempts": 3}
                for status in ("waiting_for_input", *TERMINAL_STATUSES)
            ],
        )
    before = rows(database)
    database.migrate()
    assert revision(database) == head_revision()
    assert rows(database) == before
    assert COUNTER_CHECK in {
        check["name"] for check in inspect(database.engine).get_check_constraints("runs")
    }
    with pytest.raises(IntegrityError) as error, database.engine.begin() as connection:
        connection.execute(insert(Run).values(session_id="session", status="queued"))
    assert_pg_error(error.value, "23505", ACTIVE_INDEX)
    for model, typo, constraint in (
        (Session, "archive", "ck_sessions_status"),
        (Run, "waitng_for_input", "ck_runs_status"),
    ):
        with pytest.raises(IntegrityError) as error, database.engine.begin() as connection:
            values = {"id": "invalid", "status": typo}
            if model is Run:
                values.update(id=uuid4(), session_id="session")
            connection.execute(insert(model).values(**values))
        assert_pg_error(error.value, "23514", constraint)
    with pytest.raises(IntegrityError) as error, database.engine.begin() as connection:
        connection.execute(update(Run).values(reconcile_attempts=-1))
    assert_pg_error(error.value, "23514", COUNTER_CHECK)

    result = database.alembic("downgrade", INITIAL_REVISION)
    assert result.returncode == 0, result.stdout + result.stderr
    assert revision(database) == INITIAL_REVISION
    assert rows(database) == before
    assert inspect(database.engine).get_indexes("runs") == []
    assert inspect(database.engine).get_check_constraints("runs") == []
    assert inspect(database.engine).get_check_constraints("sessions") == []
    # После отката счётчик снова может быть отрицательным; пробную запись откатываем.
    with database.engine.connect() as connection:
        assert connection.execute(update(Run).values(reconcile_attempts=-1)).rowcount > 0
        connection.rollback()
    database.migrate()
    assert revision(database) == head_revision()
    assert rows(database) == before
    with pytest.raises(IntegrityError) as error, database.engine.begin() as connection:
        connection.execute(update(Run).values(reconcile_attempts=-1))
    assert_pg_error(error.value, "23514", COUNTER_CHECK)


def test_duplicate_active_runs_abort_upgrade_without_data_or_revision_changes(
    database: Database,
) -> None:
    database.migrate(INITIAL_REVISION)
    with database.engine.begin() as connection:
        connection.execute(insert(Session).values(id="session", status="active"))
        connection.execute(
            insert(Run),
            [
                {"id": uuid4(), "session_id": "session", "status": status}
                for status in ("waiting_for_input", "queued")
            ],
        )
    before = rows(database)
    result = database.alembic("upgrade", "head")
    assert result.returncode != 0
    assert ACTIVE_INDEX in result.stderr
    assert rows(database) == before
    assert revision(database) == INITIAL_REVISION
    # PostgreSQL откатил всю ревизию, включая ограничения до создания индекса.
    assert inspect(database.engine).get_check_constraints("runs") == []
    assert inspect(database.engine).get_check_constraints("sessions") == []


def test_fresh_upgrade_matches_orm_and_downgrade_can_be_reapplied(database: Database) -> None:
    database.migrate()
    database.migrate()  # Повторный запуск ничего не ломает.
    with database.engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_server_default": True})
        assert compare_metadata(context, Base.metadata) == []
    assert revision(database) == head_revision()
    result = database.alembic("downgrade", INITIAL_REVISION)
    assert result.returncode == 0, result.stdout + result.stderr
    assert revision(database) == INITIAL_REVISION
    assert inspect(database.engine).get_indexes("runs") == []
    assert inspect(database.engine).get_check_constraints("runs") == []
    assert inspect(database.engine).get_check_constraints("sessions") == []
    database.migrate()
    assert revision(database) == head_revision()
    result = database.alembic("downgrade", "base")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not {"sessions", "runs"} & set(inspect(database.engine).get_table_names())
    database.migrate()
    assert revision(database) == head_revision()


def test_negative_counter_aborts_upgrade_without_data_or_revision_changes(
    database: Database,
) -> None:
    database.migrate(INITIAL_REVISION)
    with database.engine.begin() as connection:
        connection.execute(insert(Session).values(id="session", status="active"))
        connection.execute(
            insert(Run).values(session_id="session", status="queued", reconcile_attempts=-1)
        )
    before = rows(database)
    previous_checks = inspect(database.engine).get_check_constraints("runs")
    previous_indexes = inspect(database.engine).get_indexes("runs")
    result = database.alembic("upgrade", "head")
    assert result.returncode != 0
    assert COUNTER_CHECK in result.stderr
    assert revision(database) == INITIAL_REVISION
    assert rows(database) == before
    assert inspect(database.engine).get_check_constraints("runs") == previous_checks
    assert inspect(database.engine).get_indexes("runs") == previous_indexes


def test_pending_delivery_migration_preserves_generation_and_can_be_reapplied(
    database: Database,
) -> None:
    previous = "9b4d2c6e8f10"
    database.migrate(previous)
    identifier = uuid4()
    with database.engine.begin() as connection:
        connection.execute(insert(Session).values(id="session", status="active"))
        connection.execute(
            insert(Run).values(
                id=identifier, session_id="session", status="queued", reconcile_attempts=2
            )
        )
    before = rows(database)
    database.migrate()
    assert rows(database) == before
    with database.engine.begin() as connection:
        assert connection.scalar(select(Run.reconcile_pending)) is False
        assert connection.scalar(select(Run.last_queue_check_at)) is None
        connection.execute(
            update(Run).values(reconcile_pending=True, last_queue_check_at=Run.updated_at)
        )
    before = rows(database)
    result = database.alembic("downgrade", previous)
    assert result.returncode == 0, result.stdout + result.stderr
    assert rows(database) == before
    database.migrate()
    with database.engine.connect() as connection:
        assert connection.scalar(select(Run.reconcile_pending)) is False
        assert connection.scalar(select(Run.last_queue_check_at)) is None
