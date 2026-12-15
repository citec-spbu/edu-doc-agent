"""Предпросмотр PDF нормативного корпуса (не пользовательских документов)."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from edu_doc_agent.config import get_settings
from edu_doc_agent.retrieval.sources import SOURCE_ROUTE, source_pdf

router = APIRouter(tags=["regulations"])


@router.get(SOURCE_ROUTE, response_class=FileResponse)
def preview_regulation(
    doc_id: Annotated[str, Query(min_length=1, max_length=256)],
    edition: Annotated[str, Query(min_length=1, max_length=512)],
    sha256: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
) -> FileResponse:
    path = source_pdf(get_settings().regulation_source_dir, doc_id, edition, sha256)
    if path is None:
        raise HTTPException(status_code=404, detail="Оригинал этой редакции недоступен.")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=path.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "no-store"},
    )
