"""Exercise the UI client against actual FastAPI routes with existing DAO doubles."""

import httpx
import pytest

from tests.unit.api.test_documents_contract import CONTENT
from ui.api_client import APIClient, APIError


@pytest.fixture
def ui_api(monkeypatch, documents_api, client):
    original = httpx.Client

    class Transport(httpx.BaseTransport):
        def handle_request(self, request):
            request.read()
            response = documents_api.client.request(
                request.method, str(request.url), headers=request.headers, content=request.content
            )
            return httpx.Response(
                response.status_code, headers=response.headers, content=response.content
            )

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=Transport(), **kwargs))
    return APIClient("http://testserver"), documents_api


def test_real_routes_upload_list_download_delete_process_status(ui_api):
    api, state = ui_api
    session_id = "synthetic-session"
    document = api.upload(session_id, "синтетика.pdf", CONTENT, "application/pdf", "rpd")
    assert document.doc_type == "rpd"
    assert api.documents(session_id) == [document]
    assert api.download(session_id, document.id) == CONTENT
    assert api.documents("other") == []
    api.delete(session_id, document.id)
    assert api.documents(session_id) == []
    run = api.process(session_id)
    status = api.status(session_id, run.run_id)
    assert status.status == "queued" and status.updated_at is not None
    with pytest.raises(APIError) as error:
        api.process(session_id)
    assert error.value.status == 409
    with pytest.raises(APIError) as error:
        api.status("other", run.run_id)
    assert error.value.status == 404
