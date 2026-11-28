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
