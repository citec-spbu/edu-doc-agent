import json

import pytest

from ui.browser_storage import InvalidWorkspaceIndex, encode_index, restore_index
from ui.models import Document, Project, Run

from .test_api_client import DOC, RUN


def test_roundtrip_retains_identity_and_recovery_ids_without_document_bytes():
    first = Project("s1", "Название", "Описание", run_id="r1")
    first.documents = [Document(**DOC)]
    first.downloads = {"doc-1": b"private file content"}
    first.run = Run(**RUN)
    first.run_uncertain = True
    first.pending_deletes = {"doc-1": "synthetic.pdf"}
    second = Project("s2", "Вторая")
    encoded = encode_index({"s1": first, "s2": second}, "s2")
    restored, selected = restore_index(encoded)
    assert selected == "s2" and list(restored) == ["s1", "s2"]
    assert restored["s1"].name == "Название" and restored["s1"].description == "Описание"
    assert restored["s1"].run_id == "r1" and restored["s1"].run is None
    assert restored["s1"].run_uncertain
    assert restored["s1"].pending_deletes == {"doc-1": "synthetic.pdf"}
    assert restored["s1"].documents == [] and restored["s1"].downloads == {}
    assert not restored["s1"].documents_loaded
    assert "private file content" not in encoded and "size_bytes" not in encoded


def test_url_takes_precedence_without_discarding_saved_workspaces():
    raw = encode_index({"s1": Project("s1", "First", run_id="old")}, "s1")
    restored, selected = restore_index(raw, "s2", "new")
    assert selected == "s2" and restored["s2"].run_id == "new"
    assert restored["s1"].name == "First" and restored["s1"].run_id == "old"
    restored, selected = restore_index(raw, "s1", "new")
    assert restored[selected].name == "First" and restored[selected].run_id == "new"


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "",
        "null",
        "[]",
        '{"version":2}',
        '{"projects":[{"session_id":13,"name":"bad"}]}',
        json.dumps({"projects": [{"session_id": "s", "name": "A"}] * 2}),
    ],
)
def test_invalid_saved_state_is_rejected(raw):
    with pytest.raises(InvalidWorkspaceIndex):
        restore_index(raw)


def test_empty_browser_does_not_create_a_project():
    projects, selected = restore_index(None)
    assert projects == {} and selected is None


def test_known_url_still_opens_a_session_without_a_saved_index():
    projects, selected = restore_index(None, "known-session", "known-run")
    assert selected == "known-session" and len(projects) == 1
    assert projects[selected].run_id == "known-run"


def test_stale_selection_falls_back_to_existing_project_without_creating_one():
    raw = encode_index({"s1": Project("s1", "First")}, "missing")
    projects, selected = restore_index(raw)
    assert selected == "s1" and list(projects) == ["s1"]
