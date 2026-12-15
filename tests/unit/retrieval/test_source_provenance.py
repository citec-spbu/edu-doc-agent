"""Страницы наследуются от исходных блоков, а не угадываются по тексту."""

from pathlib import Path

from edu_doc_agent.parsing.common import table_block
from edu_doc_agent.parsing.models import Block, BlockKind, ParsedDocument
from edu_doc_agent.parsing.pdf_parser import (
    _append_continuation,
    _Layout,
    _Line,
    _paragraph,
    _Table,
)
from edu_doc_agent.retrieval.corpus.acts import chunk_act
from edu_doc_agent.retrieval.corpus.chunker import chunk_document, split_long
from edu_doc_agent.retrieval.corpus.models import CorpusDocument, DocumentInfo, Fragment, Overrides
from edu_doc_agent.retrieval.corpus.prof_standard import card_from_pdf, chunk_prof_standard
from edu_doc_agent.retrieval.sources import build_source_index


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


def test_paragraph_preserves_physical_pages() -> None:
    lines = [
        _Line("A paragraph", 72, 200, 700, 712, 12, False, 1),
        _Line("continues here.", 72, 200, 80, 92, 12, False, 2),
    ]
    block = _paragraph(lines, _Layout(12, 72, 90, 540, 14))
    assert block is not None
    assert block.text == "A paragraph continues here."
    assert block.source_pages == [2, 3]
    assert "source_pages" not in ParsedDocument("test.pdf", [block]).to_dict()["blocks"][0]


def test_table_row_pages_survive_continuation_and_empty_rows() -> None:
    first = _Table(
        page=0,
        top=100,
        bottom=780,
        height=800,
        xs=[0, 100, 200],
        grid=[[("h1", "Код"), ("h2", "Название")], [("a", "02.03.02"), ("b", "Начало")]],
    )
    second = _Table(
        page=1,
        top=20,
        bottom=300,
        height=800,
        xs=[0, 100, 200],
        grid=[
            [("h3", "Код"), ("h4", "Название")],
            [("c", ""), ("d", "продолжения")],
            [("e", "02.03.03"), ("f", "Другая строка")],
            [("g", ""), ("h", "")],
        ],
    )
    _append_continuation(first, second)
    block = table_block(first.grid, source_row_pages=first.row_pages)
    assert block is not None
    assert block.rows == [
        ["Код", "Название"],
        ["02.03.02", "Начало продолжения"],
        ["02.03.03", "Другая строка"],
    ]
    assert block.source_row_pages == [[1], [1, 2], [2]]
    assert block.source_pages == [1, 2]


def test_direction_list_preserves_individual_row_pages() -> None:
    info = DocumentInfo(
        doc_id="order-1061",
        doc_type="federal_act",
        title="Перечень",
        edition="1",
        source_file="list.pdf",
    )
    blocks = [
        Block(BlockKind.HEADING, "Перечень направлений подготовки", source_pages=[1]),
        Block(
            BlockKind.TABLE,
            rows=[
                ["02.03.02", "Фундаментальная информатика", "Бакалавр"],
                ["02.03.03", "Математическое обеспечение", "Бакалавр"],
            ],
            source_pages=[2, 3],
            source_row_pages=[[2], [3]],
        ),
    ]
    doc = chunk_act(ParsedDocument("list.pdf", blocks), info, "list")
    by_id = {f.id: f for f in doc.fragments}
    assert by_id["order-1061:02.03.02"].source_pages == [2]
    assert by_id["order-1061:02.03.03"].source_pages == [3]
    assert "Квалификация: Бакалавр" in by_id["order-1061:02.03.03"].text


def _fgos() -> tuple[ParsedDocument, DocumentInfo]:
    info = DocumentInfo(
        doc_id="fgos-02.03.02",
        doc_type="fgos",
        title="ФГОС",
        edition="1",
        source_file="fgos.pdf",
    )
    blocks = [
        Block(BlockKind.HEADING, "I. Общие положения", source_pages=[1]),
        Block(BlockKind.PARAGRAPH, "1.1. Требование.", source_pages=[2]),
        Block(BlockKind.PARAGRAPH, "Продолжение требования.", source_pages=[3]),
        Block(BlockKind.PARAGRAPH, "1.2. Компетенции:", source_pages=[4]),
        Block(
            BlockKind.TABLE,
            rows=[["Компетенции"], ["УК-1. Способен анализировать."], ["ОПК-1. Способен решать."]],
            source_pages=[4, 5],
            source_row_pages=[[4], [4], [5]],
        ),
    ]
    return ParsedDocument("fgos.pdf", blocks), info


def test_fgos_clause_and_competency_pages() -> None:
    parsed, info = _fgos()
    doc = chunk_document(parsed, info)
    by_id = {f.id: f for f in doc.fragments}
    assert by_id["fgos-02.03.02:1.1"].source_pages == [2, 3]
    assert by_id["fgos-02.03.02:1.2:УК-1"].source_pages == [4]
    assert by_id["fgos-02.03.02:1.2:ОПК-1"].source_pages == [5]
    original = by_id["fgos-02.03.02:1.1"]
    assert "source_pages" not in original.model_dump()
    long = original.model_copy(update={"text": "Предложение. " * 300})
    parts = split_long(long)
    assert len(parts) > 1
    assert all(f.source_pages == [2, 3] for f in parts)
    assert "".join(f.text for f in parts) == long.text


def test_manual_replacement_does_not_inherit_unverified_pages() -> None:
    parsed, info = _fgos()
    fid = "fgos-02.03.02:1.1"
    doc = chunk_document(parsed, info, Overrides(replace={fid: "Новый текст."}))
    assert next(f for f in doc.fragments if f.id == fid).source_pages == []


def test_prof_standard_card_keeps_function_pages() -> None:
    lines = [
        "I. Общие сведения",
        "Разработка ПО",
        "III. Характеристика функций",
        "3.1. Обобщенная трудовая функция",
        "Наименование",
        "Разработка",
        "Код",
        "A",
        "Уровень квалификации",
        "3",
        "3.1.1. Трудовая функция",
        "Наименование",
        "Кодирование",
        "Код",
        "A/01.3",
        "Уровень квалификации",
        "3",
        "Трудовые действия",
        "Написание кода",
        "Необходимые знания",
        "Алгоритмы",
    ]
    pages = [[1]] * 3 + [[2]] * 7 + [[3]] * 9 + [[4]] * 2
    doc = chunk_prof_standard(
        "\n".join(lines),
        "ps.pdf",
        line_pages=pages,
        doc_id="ps-06.001",
        title="Профстандарт",
        edition="1",
    )
    by_id = {f.id: f for f in doc.fragments}
    assert by_id["ps-06.001:A"].source_pages == [2]
    assert by_id["ps-06.001:A/01.3"].source_pages == [3, 4]
    assert by_id["ps-06.001:general"].source_pages == [1, 2]


def test_prof_standard_pdf_output_is_unchanged(tmp_path: Path) -> None:
    pdf = tmp_path / "source.pdf"
    _write_pdf(pdf)
    marks: list[list[int]] = []
    text = card_from_pdf(pdf, line_pages=marks)
    assert text == card_from_pdf(pdf)
    assert marks == [[1], [2]]
    assert len(text.splitlines()) == len(marks)


def test_index_uses_provenance_for_transformed_text(tmp_path: Path) -> None:
    pdf = tmp_path / "source.pdf"
    _write_pdf(pdf)
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text("sources:\n  - file: source.pdf\n    type: federal_act\n", encoding="utf-8")
    info = DocumentInfo(
        doc_id="order-1061",
        doc_type="federal_act",
        title="Перечень",
        edition="1",
        source_file=pdf.name,
    )
    fragment = Fragment(
        id="order-1061:02.03.02",
        doc_type="federal_act",
        doc_id=info.doc_id,
        edition=info.edition,
        kind="direction",
        number="02.03.02",
        path="Перечень",
        text="02.03.02\nКвалификация: Бакалавр",
        source_pages=[2],
    )
    index = build_source_index(manifest, [CorpusDocument(document=info, fragments=[fragment])])
    clause = index.documents[0].clauses[fragment.id]
    assert (clause.page, clause.page_end) == (2, 2)


def test_federal_law_preserves_unit_pages() -> None:
    info = DocumentInfo(
        doc_id="273-fz",
        doc_type="federal_act",
        title="Закон",
        edition="1",
        source_file="law.pdf",
    )
    blocks = [
        Block(BlockKind.HEADING, "Глава 1. Общие положения", source_pages=[1]),
        Block(BlockKind.HEADING, "Статья 1. Предмет регулирования", source_pages=[1]),
        Block(
            BlockKind.PARAGRAPH, "1. Настоящий закон устанавливает требования.", source_pages=[2]
        ),
        Block(BlockKind.PARAGRAPH, "Продолжение первой части.", source_pages=[3]),
        Block(BlockKind.PARAGRAPH, "2. Второе требование.", source_pages=[4]),
    ]
    doc = chunk_act(ParsedDocument("law.pdf", blocks), info, "law")
    by_id = {f.id: f for f in doc.fragments}
    assert by_id["273-fz:ст.1:ч.1"].source_pages == [2, 3]
    assert by_id["273-fz:ст.1:ч.2"].source_pages == [4]
