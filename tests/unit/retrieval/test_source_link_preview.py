"""Контракт HTTP предпросмотра и гиперссылки в DOCX."""

import io
from types import SimpleNamespace
from unittest.mock import patch

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from fastapi import FastAPI
from fastapi.testclient import TestClient

from edu_doc_agent.api.regulations_router import router
from edu_doc_agent.reporting.protocol import _hyperlink


def test_preview_returns_inline_pdf(tmp_path):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"%PDF-1.4\nfixture")
    app = FastAPI()
    app.include_router(router)
    params = {"doc_id": "fgos-test", "edition": "ред. 1", "sha256": "a" * 64}
    with (
        patch(
            "edu_doc_agent.api.regulations_router.get_settings",
            return_value=SimpleNamespace(regulation_source_dir=tmp_path),
        ),
        patch("edu_doc_agent.api.regulations_router.source_pdf", return_value=path) as resolve,
        TestClient(app) as client,
    ):
        response = client.get("/api/v1/regulations/source", params=params)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"].startswith("inline")
        assert response.content == path.read_bytes()
        resolve.assert_called_once_with(tmp_path, "fgos-test", "ред. 1", "a" * 64)
        resolve.return_value = None
        assert client.get("/api/v1/regulations/source", params=params).status_code == 404


def test_docx_hyperlink_keeps_page_anchor():
    doc = Document()
    url = "http://localhost:8000/api/v1/regulations/source?doc_id=test#page=2"
    _hyperlink(doc.add_paragraph(), "Открыть норматив (стр. 2)", url)
    buffer = io.BytesIO()
    doc.save(buffer)
    restored = Document(io.BytesIO(buffer.getvalue()))
    assert any(
        rel.reltype == RT.HYPERLINK and rel.target_ref == url for rel in restored.part.rels.values()
    )
