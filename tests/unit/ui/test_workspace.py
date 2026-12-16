from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from ui.api_client import APIClient, APIError
from ui.models import Document, Project, Run, SessionMetadata, Snapshot, reconcile_projects
from ui.workspace import (
    answer_question,
    cancel_run,
    check_message_uploads,
    delete_document,
    load_conversation,
    refresh_run,
    retry_pending_message,
    start_run,
    upload_files,
)

from .test_api_client import DOC, MESSAGE, QUESTION, RUN, SNAPSHOT


def test_sidebar_reconciliation_applies_lifecycle_metadata_and_removes_deleted_chats():
    project = Project("session", "Local", draft_text="keep draft")
    projects = {project.session_id: project}

    _, changed = reconcile_projects(
        projects,
        [
            SessionMetadata(
                session_id="session",
                title="Renamed",
                status="archived",
                pinned=True,
                updated_at=datetime(2026, 12, 12, tzinfo=UTC),
            ),
            SessionMetadata(session_id="new", title="New chat"),
        ],
    )
    assert changed and projects["session"] is project
    assert project.name == "Renamed" and project.archived and project.pinned
    assert project.draft_text == "keep draft" and "new" in projects

    _, changed = reconcile_projects(
        projects,
        [SessionMetadata(session_id="session", title="Renamed", status="active", pinned=False)],
    )
    assert changed and "new" in projects

    removed, changed = reconcile_projects(
        projects,
        [SessionMetadata(session_id="session", title="Renamed", status="active", pinned=False)],
        confirmed_missing={"new"},
    )
    assert changed and removed == {"new"} and not project.archived and not project.pinned

    removed, changed = reconcile_projects(
        projects,
        [SessionMetadata(session_id="session", title="Renamed", status="active")],
    )
    assert not changed and not removed and set(projects) == {"session"}


def test_partial_upload_and_server_list():
    api = Mock(spec=APIClient)
    doc = Document(**DOC)
    api.upload.side_effect = [doc, APIError("Сбой"), doc]
    api.documents.return_value = [doc]
    project = Project("session", "Local")
    upload_files(project, api, [("a.pdf", b"a", "application/pdf")] * 3)
    assert api.upload.call_count == 3
    assert [level for level, _ in project.notices] == ["success", "error", "success"]
    assert "мог сохраниться" in project.notices[1][1]
    assert project.documents == [doc]
    assert project.upload_epoch == 1
    api.process.assert_not_called()


def test_document_list_activity_advances_project_after_unknown_upload():
    api = Mock(spec=APIClient)
    doc = Document(**DOC)
    api.upload.side_effect = APIError("Сбой", 503)
    api.documents.return_value = [doc]
    project = Project("session", "Local", updated_at=datetime(2026, 11, 27, tzinfo=UTC))

    upload_files(project, api, [(doc.filename, b"file", doc.content_type)])

    assert project.updated_at == doc.created_at
    assert project.documents == [doc]


def test_hidden_delete_retains_id_until_confirmed():
    api = Mock(spec=APIClient)
    api.delete.side_effect = [APIError("Сбой", 500), None]
    api.documents.return_value = []
    project = Project("session", "Local", documents=[Document(**DOC)])
    delete_document(project, api, "doc-1", "a.pdf")
    assert project.pending_deletes == {"doc-1": "a.pdf"}
    assert project.documents == []
    delete_document(project, api, "doc-1", "a.pdf")
    assert not project.pending_deletes
    assert api.delete.call_count == 2


@pytest.mark.parametrize("status", [409, 503, None])
def test_unknown_start_does_not_fabricate_id(status):
    api = Mock(spec=APIClient)
    api.process.side_effect = APIError("Сбой", status)
    api.snapshot.return_value = None
    project = Project("s", "Local")
    start_run(project, api, "сверь документы")
    assert project.run_id is None and project.run is None
    assert "неизвестен" in project.notices[0][1]
    assert api.process.call_count == 1


def test_unknown_start_recovers_active_run_from_snapshot_without_reposting():
    api = Mock(spec=APIClient)
    api.process.side_effect = APIError("Сбой", 503)
    api.snapshot.return_value = Snapshot(**SNAPSHOT)
    project = Project("session", "Local")
    start_run(project, api, "сверь документы")
    assert project.active and project.run_id == "run-1"
    assert "Показан запуск" in project.notices[0][1]
    api.process.assert_called_once()


def test_poll_failure_preserves_status_and_sessions_are_isolated():
    api = Mock(spec=APIClient)
    api.process.return_value = Run(**RUN)
    api.snapshot.return_value = None
    first, second = Project("session", "First"), Project("other", "Second")
    start_run(first, api, "сверь документы", "check")
    start_run(first, api, "сверь документы", "check")
    api.process.assert_called_once_with("session", "сверь документы", "check")
    api.status.side_effect = APIError("Сбой")
    with pytest.raises(APIError):
        refresh_run(first, api)
    assert first.run.status == "queued"
    assert second.run is None and second.documents == []
    api.status.side_effect = None
    api.status.return_value = Run(**{**RUN, "status": "completed"})
    refresh_run(first, api)
    assert not first.active


def test_zip_upload_skips_unsupported_files_with_one_warning_and_preserves_partial_success():
    from .test_archives import make_zip

    api = Mock(spec=APIClient)
    api.upload.side_effect = [Document(**DOC), APIError("Сбой"), Document(**DOC)]
    api.documents.return_value = [Document(**DOC)]
    content = make_zip(
        [
            ("plan.pdf", b"pdf"),
            ("readme.txt", b"text"),
            ("rpd.docx", b"docx"),
            ("notes.exe", b"no"),
            ("image.png", b"no"),
            ("matrix.xlsx", b"xlsx"),
            ("other.json", b"no"),
        ]
    )
    project = Project("session", "Local")
    upload_files(project, api, [("package.zip", content, "application/zip")])
    assert [call.args[1] for call in api.upload.call_args_list] == [
        "plan.pdf",
        "rpd.docx",
        "matrix.xlsx",
    ]
    assert api.upload.call_count == 3
    warnings = [message for level, message in project.notices if level == "warning"]
    assert len(warnings) == 1 and "и 1 других" in warnings[0]
    assert "other.json" not in warnings[0]
    assert sum(level == "success" for level, _ in project.notices) == 2
    assert any(
        "мог сохраниться" in message for level, message in project.notices if level == "error"
    )
    api.process.assert_not_called()


def test_bad_zip_does_not_block_an_independent_file_or_valid_archive():
    from .test_archives import make_zip

    api = Mock(spec=APIClient)
    api.upload.return_value = Document(**DOC)
    api.documents.return_value = []
    project = Project("session", "Local")
    upload_files(
        project,
        api,
        [
            ("broken.zip", b"bad zip", "application/zip"),
            ("direct.pdf", b"pdf", "application/pdf"),
            ("valid.zip", make_zip([("inner.pdf", b"inner")]), "application/zip"),
        ],
    )
    assert api.upload.call_count == 2
    assert any(level == "error" and "broken.zip" in message for level, message in project.notices)


def test_unsupported_only_zip_never_calls_upload():
    from .test_archives import make_zip

    api = Mock(spec=APIClient)
    api.documents.return_value = []
    project = Project("session", "Local")
    upload_files(
        project, api, [("only.zip", make_zip([("other.txt", b"text")]), "application/zip")]
    )
    api.upload.assert_not_called()
    assert len(project.notices) == 1 and project.notices[0][0] == "warning"


def test_corruption_in_later_zip_member_prevents_uploading_any_member_of_that_zip():
    from zipfile import ZIP_STORED

    from .test_archives import make_zip

    api = Mock(spec=APIClient)
    api.documents.return_value = []
    project = Project("session", "Local")
    data = make_zip([("one.pdf", b"payload-one"), ("two.pdf", b"payload-two")], ZIP_STORED)
    data = data.replace(b"payload-two", b"corrupt-two")
    upload_files(project, api, [("corrupt.zip", data, "application/zip")])
    api.upload.assert_not_called()
    assert project.notices[0][0] == "error"


def test_multiple_zips_produce_one_unsupported_warning_each_and_empty_zip_is_explicit():
    from .test_archives import make_zip

    api = Mock(spec=APIClient)
    api.documents.return_value = []
    project = Project("session", "Local")
    upload_files(
        project,
        api,
        [
            (
                "one.zip",
                make_zip([("one.txt", b"ignore"), ("two.exe", b"ignore")]),
                "application/zip",
            ),
            ("two.ZIP", make_zip([("three.png", b"ignore")]), "application/octet-stream"),
            ("empty.zip", make_zip([]), "application/zip"),
        ],
    )
    api.upload.assert_not_called()
    assert len(project.notices) == 3
    assert sum("Не поддерживаются" in message for _, message in project.notices) == 2
    assert "пуст" in project.notices[-1][1]


def test_upload_report_counts_responses_without_guessing_from_document_list():
    api = Mock(spec=APIClient)
    api.upload.side_effect = [Document(**DOC), APIError("Нет подтверждения"), Document(**DOC)]
    api.documents.return_value = []  # Absence is not proof that the timed-out POST rolled back.
    project = Project("session", "Local")
    upload_files(
        project,
        api,
        [(name, b"synthetic", "application/pdf") for name in ("a.pdf", "b.pdf", "c.pdf")],
    )
    report = project.last_upload
    assert report.summary == "Загружено: 2; не подтверждено: 1"
    assert [(item.filename, item.status) for item in report.items] == [
        ("a.pdf", "confirmed"),
        ("b.pdf", "unconfirmed"),
        ("c.pdf", "confirmed"),
    ]
    assert project.documents == []
    assert api.upload.call_count == 3


def test_bulk_delete_tracks_partial_results_hidden_files_progress_and_manual_retry():
    from ui.workspace import delete_documents

    api = Mock(spec=APIClient)
    project = Project("s", "Local")
    project.selected_documents = {"a", "b", "c"}
    api.delete.side_effect = [
        None,
        APIError("Очистка не подтверждена", 500),
        APIError("Активный run", 409),
    ]
    api.documents.return_value = [Document(**{**DOC, "id": "c", "session_id": "s"})]
    progress = []
    report = delete_documents(
        project,
        api,
        [("a", "a.pdf"), ("b", "b.pdf"), ("c", "c.pdf")],
        lambda done, total, name: progress.append((done, total, name)),
    )
    assert api.delete.call_count == 3
    assert [call.args for call in api.delete.call_args_list] == [("s", "a"), ("s", "b"), ("s", "c")]
    assert report.summary == "Удалено: 1; не подтверждено: 2"
    assert project.pending_deletes == {"b": "b.pdf", "c": "c.pdf"}
    assert project.selected_documents == {"c"}  # Hidden b is retained for retry, not selection.
    assert progress[0] == (0, 3, "a.pdf") and progress[-1] == (3, 3, "c.pdf")
    assert [item[0] for item in progress] == [0, 1, 1, 2, 2, 3]
    api.delete.side_effect = None
    delete_document(project, api, "b", "b.pdf")
    assert project.pending_deletes == {"c": "c.pdf"}
    assert report.summary == "Удалено: 2; не подтверждено: 1"


def test_bulk_delete_does_not_start_during_a_known_active_run():
    from ui.workspace import delete_documents

    api = Mock(spec=APIClient)
    project = Project("s", "Local", run=Run(**RUN), selected_documents={"a"})
    assert delete_documents(project, api, [("a", "a.pdf")]) is None
    api.delete.assert_not_called()
    assert project.selected_documents == {"a"} and not project.pending_deletes


def test_refresh_prunes_selection_only_after_a_successful_list_read():
    from ui.workspace import refresh_documents

    api = Mock(spec=APIClient)
    project = Project("s", "Local", selected_documents={"a", "b"})
    api.documents.side_effect = APIError("Сеть")
    with pytest.raises(APIError):
        refresh_documents(project, api)
    assert project.selected_documents == {"a", "b"}
    api.documents.side_effect = None
    api.documents.return_value = [Document(**{**DOC, "id": "b"})]
    refresh_documents(project, api)
    assert project.selected_documents == {"b"}


def test_conversation_loads_dialogue_outputs_and_active_run():
    api = Mock(spec=APIClient)
    protocol = {**DOC, "id": "doc-2", "kind": "check_protocol", "run_id": "run-1"}
    api.snapshot.return_value = Snapshot(**{**SNAPSHOT, "documents": [DOC, protocol]})
    project = Project("session", "Local")
    load_conversation(project, api)
    assert [m.content for m in project.messages] == ["сверь документы", "Найдено 2 нарушения."]
    assert [doc.id for doc in project.outputs] == ["doc-2"]
    assert [doc.id for doc in project.documents] == ["doc-1", "doc-2"]
    assert project.run_id == "run-1" and project.run.question.question_id == "q-1"


def test_document_list_keeps_all_kinds_deduplicated_and_prunes_deleted_history_files():
    from ui.workspace import refresh_documents

    api = Mock(spec=APIClient)
    input_doc = Document(**DOC)
    corrected = Document(**{**DOC, "id": "doc-2", "kind": "corrected_document", "run_id": "run-1"})
    protocol = Document(**{**DOC, "id": "doc-3", "kind": "check_protocol", "run_id": "run-1"})
    project = Project("session", "Local", downloads={"doc-3": b"cached"})
    api.documents.return_value = [input_doc, corrected, protocol, protocol]

    refresh_documents(project, api)

    assert [doc.id for doc in project.documents] == ["doc-1", "doc-2", "doc-3"]
    assert [doc.id for doc in project.outputs] == ["doc-2", "doc-3"]
    assert project.downloads == {"doc-3": b"cached"}

    api.documents.return_value = [input_doc, corrected]
    refresh_documents(project, api)
    assert [doc.id for doc in project.outputs] == ["doc-2"]
    assert project.downloads == {}


def test_conversation_read_failure_keeps_last_known_state():
    api = Mock(spec=APIClient)
    api.snapshot.return_value = Snapshot(**SNAPSHOT)
    project = Project("session", "Local")
    load_conversation(project, api)
    api.snapshot.side_effect = APIError("Сбой")
    load_conversation(project, api)
    assert len(project.messages) == 2
    assert project.notices[-1][0] == "error"


def test_answer_goes_to_the_open_question_once():
    api = Mock(spec=APIClient)
    api.snapshot.return_value = None
    api.reply.return_value = Run(**RUN)
    project = Project("session", "Local")
    project.run = Run(**{**RUN, "status": "waiting_for_input", "question": QUESTION})
    project.run_id = "run-1"
    answer_question(project, api, "Применить")
    api.reply.assert_called_once_with("session", "run-1", "q-1", "Применить")
    answer_question(project, api, "Применить")  # вопроса больше нет: запуск в очереди
    assert api.reply.call_count == 1


def test_failed_answer_and_cancel_keep_the_run():
    api = Mock(spec=APIClient)
    api.reply.side_effect = APIError("Сбой", 409)
    api.cancel.side_effect = APIError("Сбой", 503)
    project = Project("session", "Local")
    waiting = Run(**{**RUN, "status": "waiting_for_input", "question": QUESTION})
    project.run, project.run_id = waiting, "run-1"
    answer_question(project, api, "Отклонить")
    assert project.run is waiting and "Ответ не отправлен" in project.notices[0][1]
    cancel_run(project, api)
    assert project.run is waiting and "не отменён" in project.notices[0][1]


def test_running_cancel_acknowledgement_keeps_slot_until_later_poll():
    api = Mock(spec=APIClient)
    requested = "2026-12-12T10:00:00Z"
    api.cancel.return_value = Run(**{**RUN, "status": "running", "cancel_requested_at": requested})
    project = Project("session", "Local")
    project.run = Run(**{**RUN, "status": "running"})
    project.run_id = "run-1"

    cancel_run(project, api)

    assert project.active
    assert project.run.cancel_requested_at.isoformat().startswith("2026-12-12T10:00:00")
    api.snapshot.assert_not_called()


def test_retry_pending_text_only_message_processes_stable_id_and_clears_draft():
    api = Mock(spec=APIClient)
    user_message = {
        **MESSAGE,
        "id": "stable-message",
        "content": "сверь документы",
        "run_id": None,
    }
    snapshot = Snapshot(
        **{
            **SNAPSHOT,
            "messages": [user_message],
            "active_run": None,
            "last_run": None,
            "documents": [],
        }
    )
    api.snapshot.return_value = snapshot
    api.process.return_value = Run(**RUN)
    project = Project("session", "Local", draft_text="сверь документы")
    project.draft_message_id = "stable-message"
    project.pending_messages["stable-message"] = {
        "content": "сверь документы",
        "attachments": [],
        "files": {},
    }

    assert retry_pending_message(project, api, "stable-message")

    api.process.assert_called_once_with("session", message_id="stable-message")
    assert project.draft_text == "" and project.draft_message_id is None
    assert "stable-message" not in project.pending_messages


@pytest.mark.parametrize("status", ["queued", "running", "waiting_for_input"])
def test_check_message_uploads_respects_active_run_discovered_on_refresh(status):
    api = Mock(spec=APIClient)
    project = Project("session", "Local")
    message = {**MESSAGE, "run_id": None}
    api.snapshot.return_value = Snapshot(
        **{**SNAPSHOT, "messages": [message], "active_run": {**RUN, "status": status}}
    )

    assert not check_message_uploads(project, api, message["id"])

    assert project.active
    api.process.assert_not_called()
    api.create_message.assert_not_called()


def test_lost_process_response_is_reconciled_by_saved_message_id():
    api = Mock(spec=APIClient)
    project = Project("session", "Local")
    message = {**MESSAGE, "id": "stable-message", "run_id": None}
    snapshot = {**SNAPSHOT, "messages": [message], "active_run": None, "last_run": None}
    api.snapshot.side_effect = [
        Snapshot(**snapshot),
        APIError("synthetic connection loss"),
        Snapshot(
            **{
                **snapshot,
                "messages": [{**message, "run_id": RUN["run_id"]}],
                "active_run": RUN,
            }
        ),
    ]
    api.process.side_effect = APIError("synthetic lost process response")

    assert not check_message_uploads(project, api, "stable-message")
    assert project.pending_runs == {"stable-message"}
    assert check_message_uploads(project, api, "stable-message")
    assert not project.pending_runs
    assert project.run_id == RUN["run_id"]
    api.process.assert_called_once_with("session", message_id="stable-message")
