"""Публичная схема ответа на постановку задания."""

from uuid import UUID

import pytest
from pydantic import ValidationError

from edu_doc_agent.api.schemas import (
    MessageSubmissionRequest,
    ProcessRequest,
    ProcessResponse,
    UpdateSessionRequest,
)

RUN_ID = "fcbb00f8-380e-49af-b3a2-7b5043e7c485"


def test_process_response_defaults_and_json() -> None:
    response = ProcessResponse(run_id=RUN_ID, session_id="synthetic")

    assert response.run_id == UUID(RUN_ID)
    assert response.status == "queued"
    assert response.model_dump(mode="json") == {
        "run_id": RUN_ID,
        "session_id": "synthetic",
        "status": "queued",
    }


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"session_id": "test"}, "run_id"),
        ({"run_id": RUN_ID}, "session_id"),
        ({"run_id": "not-a-uuid", "session_id": "test"}, "run_id"),
    ],
)
def test_process_response_rejects_invalid_payload(payload: dict, field: str) -> None:
    with pytest.raises(ValidationError) as error:
        ProcessResponse.model_validate(payload)
    assert error.value.errors()[0]["loc"] == (field,)


def test_submission_preserves_whitespace_and_accepts_file_only():
    message = MessageSubmissionRequest.model_validate(
        {
            "message_id": RUN_ID,
            "content": "  original text  ",
            "attachments": [
                {
                    "attachment_id": RUN_ID,
                    "filename": "archive.zip",
                    "kind": "zip",
                    "items": [{"upload_id": RUN_ID, "filename": "inside.pdf", "status": "unknown"}],
                }
            ],
        }
    )
    assert message.content == "  original text  "
    file_only = MessageSubmissionRequest(
        message_id=RUN_ID,
        content="",
        attachments=[
            {
                "attachment_id": RUN_ID,
                "filename": "doc.pdf",
                "kind": "file",
                "items": [{"upload_id": RUN_ID, "filename": "doc.pdf", "status": "unknown"}],
            }
        ],
    )
    assert file_only.content == ""


def test_submission_requires_text_or_attachment():
    with pytest.raises(ValidationError):
        MessageSubmissionRequest(message_id=RUN_ID, content=" \t ")


def test_process_legacy_and_saved_message_payloads():
    assert ProcessRequest(message=" go ").message == "go"
    assert ProcessRequest(message_id=RUN_ID).message_id == UUID(RUN_ID)
    with pytest.raises(ValidationError):
        ProcessRequest(message="go", message_id=RUN_ID)


def test_pinned_must_be_bool_when_present():
    assert UpdateSessionRequest().model_fields_set == set()
    assert UpdateSessionRequest(pinned=False).pinned is False
    with pytest.raises(ValidationError):
        UpdateSessionRequest(pinned=None)


def test_client_cannot_claim_upload_success():
    with pytest.raises(ValidationError):
        MessageSubmissionRequest(
            message_id=RUN_ID,
            content="text",
            attachments=[
                {
                    "attachment_id": RUN_ID,
                    "filename": "file.pdf",
                    "kind": "file",
                    "items": [
                        {
                            "upload_id": RUN_ID,
                            "filename": "file.pdf",
                            "status": "uploaded",
                            "document_id": RUN_ID,
                        }
                    ],
                }
            ],
        )
