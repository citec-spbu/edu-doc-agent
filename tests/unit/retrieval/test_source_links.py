"""Проверки страниц, ссылок и защиты от подмены оригинала."""

import hashlib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from edu_doc_agent.retrieval.corpus.models import CorpusDocument, DocumentInfo, Fragment
from edu_doc_agent.retrieval.sources import (
    INDEX_NAME,
    IndexedClause,
    IndexedDocument,
    PageLocator,
    SourceIndex,
    locate_source,
    quote_matches,
    source_pdf,
    write_source_index,
)


def test_page_locator_exact_and_mult_page():
    locator = PageLocator(["Cover", "Clause begins", "and ends here.", "Appendix"])
    assert locator.locate("Clause begins") == (2, 2)
    assert locator.locate("Clause begins\nand ends here.") == (2, 3)
    assert locator.locate("missing") == (None, None)
    assert PageLocator(["same", "same"]).locate("same") == (None, None)
    assert PageLocator(["", "| УК-1 | Способен |", ""]).locate("УК-1 Способен") == (2, 2)
    assert quote_matches("| Clause | begins |", "Clause begins")
    assert not quote_matches("invented", "Clause begins")
    assert not quote_matches(" ", "Clause begins")


def _index(root: Path, relative: str = "source.pdf", page: int | None = 2):
    data = b"%PDF-1.4\nfixture"
    pdf = root / "source.pdf"
    pdf.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    document = IndexedDocument(
        doc_id="fgos-00.00.00",
        edition="ред. 1/2",
        title="Test",
        file=relative,
        sha256=digest,
        clauses={
            "fgos-00.00.00:2.1": IndexedClause(
                text_sha256=hashlib.sha256(b"Exact clause").hexdigest(),
                page=page,
                page_end=page,
            )
        },
    )
    (root / INDEX_NAME).write_text(SourceIndex(documents=[document]).model_dump_json())
    return document, pdf


def test_source_checks_edition_text_and_pdf(tmp_path):
    document, pdf = _index(tmp_path)
    args = (tmp_path, "http://localhost:8000", document.doc_id, document.edition)
    clauses = [("fgos-00.00.00:2.1", "Exact clause")]
    source = locate_source(*args, clauses)
    assert source is not None
    assert source.page == source.page_end == 2
    url = urlsplit(source.source_url)
    assert url.fragment == "page=2"
    assert parse_qs(url.query)["edition"] == [document.edition]
    assert source_pdf(tmp_path, document.doc_id, document.edition, document.sha256) == pdf
    assert locate_source(*args, [(clauses[0][0], "wrong text")]) is None
    assert locate_source(*args[:3], "wrong edition", clauses) is None
    pdf.write_bytes(b"%PDF-1.4\nchanged")
    assert locate_source(*args, clauses) is None
    assert source_pdf(tmp_path, document.doc_id, document.edition, document.sha256) is None


def test_unknown_page_opens_document_without_anchor(tmp_path):
    document, _ = _index(tmp_path, page=None)
    source = locate_source(
        tmp_path,
        "http://localhost:8000",
        document.doc_id,
        document.edition,
        [("fgos-00.00.00:2.1", "Exact clause")],
    )
    assert source is not None and source.page is None
    assert not urlsplit(source.source_url).fragment


def test_path_traversal_is_rejected(tmp_path):
    root = tmp_path / "regulations"
    root.mkdir()
    (tmp_path / "outside.pdf").write_bytes(b"%PDF-1.4\nfixture")
    document, _ = _index(root, relative="../outside.pdf")
    assert source_pdf(root, document.doc_id, document.edition, document.sha256) is None


def _write_pdf(path: Path) -> None:
    """Минимальный двухстраничный PDF с текстовым слоем, без новых зависимостей."""

    def stream(text: str) -> bytes:
        body = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode("ascii")
        return f"<< /Length {len(body)} >>\nstream\n".encode() + body + b"\nendstream"

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
        b"<< /Font << /F1 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
        b"<< /Font << /F1 5 0 R >> >> /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        stream("Clause begins"),
        stream("and ends here."),
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(data)
    data += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        data += f"{offset:010d} 00000 n \n".encode()
    data += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    path.write_bytes(data)


def test_build_index_from_actual_pdf(tmp_path):
    pdf = tmp_path / "source.pdf"
    _write_pdf(pdf)
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text("sources:\n  - file: source.pdf\n    type: fgos\n")
    info = DocumentInfo(
        doc_id="fgos-00.00.00", doc_type="fgos", title="Test", edition="1", source_file=pdf.name
    )
    common = dict(
        id="fgos-00.00.00:2.1",
        doc_type="fgos",
        doc_id=info.doc_id,
        edition=info.edition,
        kind="clause",
        number="2.1",
        path="2.1",
    )
    doc = CorpusDocument(
        document=info,
        fragments=[
            Fragment(**common, text="and ends here.", part=1),
            Fragment(**common, text="Clause begins ", part=0),
        ],
    )
    write_source_index(manifest, [doc])
    source = locate_source(
        tmp_path,
        "http://localhost:8000",
        info.doc_id,
        info.edition,
        [(common["id"], "Clause begins and ends here.")],
    )
    assert source is not None and (source.page, source.page_end) == (1, 2)
