from io import BytesIO
from pathlib import Path
from uuid import uuid4

from openpyxl import Workbook

from edu_doc_agent.dao.models import Document
from edu_doc_agent.document_diff import align_lines, document_lines, version_history


def test_history_from_leaf_after_deletion():
    deleted = uuid4()
    a, b = [
        Document(id=uuid4(), kind="corrected_document", registration_derived_from=deleted)
        for _ in range(2)
    ]
    c = Document(id=uuid4(), kind="corrected_document", derived_from=b.id)
    report = Document(id=uuid4(), kind="check_protocol", derived_from=c.id)
    docs = [a, b, c, report]
    assert version_history(docs, c.id) == [a, b, c]
    assert version_history(docs, deleted) == []
    assert version_history(docs, report.id) == []


def test_alignment():
    left, right = ["a", "b", "c"], ["b", "c", "d"]
    rows = align_lines(left, right)
    assert [(r.left_number, r.right_number) for r in rows] == [(1, None), (2, 1), (3, 2), (None, 3)]
    assert rows[0].right is None and rows[-1].left is None
    assert align_lines([], []) == []
    assert rows == align_lines(left, right)


def test_pdf_table():
    pdf = Path(__file__).parents[1] / "fixtures" / "standard_normal_01.pdf"
    lines = document_lines(pdf.name, pdf.read_bytes())
    assert "Общие положения" in lines[0]
    assert any(line.startswith("| ") for line in lines)


def test_xlsx_table_change():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "План"
    sheet.append(["Курс", "Часы"])

    def lines(hours):
        sheet["A2"] = "Анализ"
        sheet["B2"] = hours
        file = BytesIO()
        workbook.save(file)
        return document_lines("plan.xlsx", file.getvalue())

    rows = align_lines(lines(12), lines(24))
    assert rows[0].left == "# План"
    assert [(r.left, r.right) for r in rows if r.left != r.right] == [
        ("| Анализ | 12 |", "| Анализ | 24 |")
    ]
