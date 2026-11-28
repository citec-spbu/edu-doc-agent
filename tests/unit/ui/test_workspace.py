from unittest.mock import Mock

import pytest

from ui.api_client import APIClient, APIError
from ui.models import Document, Project, Run
from ui.workspace import delete_document, refresh_run, start_run, upload_files

from .test_api_client import DOC, RUN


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
    project = Project("s", "Local")
    start_run(project, api)
    assert project.run_id is None and project.run is None and project.run_uncertain
    assert api.process.call_count == 1


def test_poll_failure_preserves_status_and_sessions_are_isolated():
    api = Mock(spec=APIClient)
    api.process.return_value = Run(**RUN)
    first, second = Project("session", "First"), Project("other", "Second")
    start_run(first, api)
    start_run(first, api)
    assert api.process.call_count == 1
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
