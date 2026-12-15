"""Протокол проверки файлом DOCX: все замечания по документам, ошибки раньше предупреждений.

В чат идёт краткий итог (`orchestration/report.py`), полный протокол — этим файлом. Граф
сохраняет его в файловое хранилище сессии и возвращает в выходе запуска.
"""

import io
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from edu_doc_agent.validation.findings import Finding

PROGRAM = "Программа"
MISSING_DOCUMENTS = "Недостающие документы"
SEVERITY = {"error": "ошибка", "warning": "предупреждение"}


def rule_name(title: str) -> str:
    """Название правила в кавычках; кавычки внутри названия — «лапки»: «Объём Блока 2
    „Практика“ не менее 20 з.е.»."""
    return "«" + title.replace("«", "„").replace("»", "“") + "»"


def located(course: str | None, text: str) -> str:
    """`'Физика: текст'`; у правила уровня программы — текст без «Программа.» с заглавной:
    названия таких правил и так начинаются с «В программе»."""
    return f"{course}: {text}" if course else text[:1].upper() + text[1:]


def violation_title(f: Finding, *, with_course: bool = True) -> str:
    """Заголовок нарушения: «Ошибка. Физика: не выполнено правило «…».».

    Название правила в каталоге — требование («В программе установлены все универсальные
    компетенции ФГОС»). В перечне нарушений оно идёт в кавычках после «не выполнено
    правило»: без этого требование читается как утверждение, которое противоречит пометке
    «ошибка». `with_course=False` — в протоколе, где нарушения уже сгруппированы по документу.
    """
    course = f.course if with_course else None
    rule = located(course, f"не выполнено правило {rule_name(f.rule_title)}")
    title = f"{SEVERITY[f.severity].capitalize()}. {rule}."
    return title + (" Требует проверки человеком." if f.needs_human else "")


def unchecked_line(f: Finding) -> str:
    """Непроверенное правило: «Физика: правило «…» — нет учебного плана»."""
    return located(f.course, f"правило {rule_name(f.rule_title)} — {f.message}")


def order(findings: Iterable[Finding]) -> list[Finding]:
    """Ошибки раньше предупреждений; внутри — по документу, программа первой."""
    return sorted(
        findings,
        key=lambda f: (f.severity != "error", f.course is not None, f.course or "", f.rule_title),
    )


def by_document(findings: Iterable[Finding]) -> dict[str, list[Finding]]:
    """Нарушения по документу: сначала документы с большим числом ошибок."""
    groups: dict[str, list[Finding]] = {}
    for f in order(findings):
        groups.setdefault(f.course or PROGRAM, []).append(f)
    return dict(
        sorted(
            groups.items(),
            key=lambda kv: (-sum(f.severity == "error" for f in kv[1]), -len(kv[1]), kv[0]),
        )
    )


def counts(findings: list[Finding]) -> str:
    errors = sum(f.severity == "error" for f in findings)
    warnings = len(findings) - errors
    parts = [f"ошибок: {errors}"] if errors else []
    return ", ".join(parts + ([f"предупреждений: {warnings}"] if warnings else []))


def missing_rpd_items(findings: Iterable[Finding]) -> list[str]:
    return list(dict.fromkeys(f"РПД/РПП {name}" for f in findings for name in f.missing_rpds))


@dataclass(frozen=True)
class ProtocolHeader:
    program: str  # название программы и направление
    verdict: str
    totals: str  # «Без замечаний: …, нарушений: …, не проверено: …»
    catalog_version: str
    editions: list[str]
    created: datetime


_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
MAX_QUOTE_CHARS = 400


def quote_text(quote: str) -> str:
    """Цитата для человека: строка таблицы Markdown («| ячейка | ячейка |», «<br>» внутри
    ячейки) — текстом через «; », длинная — обрезана по границе слова."""
    text = _BREAK.sub(" ", quote).strip().strip("|")
    text = re.sub(r"\s*\|\s*", "; ", text)
    text = re.sub(r"\s+", " ", text).strip(" ;")
    if len(text) > MAX_QUOTE_CHARS:
        text = text[:MAX_QUOTE_CHARS].rsplit(" ", 1)[0].rstrip(";,") + " …"
    return text


def protocol_docx(
    header: ProtocolHeader,
    findings: list[Finding],
    *,
    missing_program_documents: Sequence[str] = (),
    resolved: Sequence[Finding] = (),
    fixes: Sequence[str] = (),
) -> bytes:
    """Протокол DOCX. `findings` — открытые замечания; `resolved` — нарушения, исправленные в
    этом запуске, `fixes` — внесённые правки (проверка с исправлением)."""
    violations = [f for f in findings if f.status == "violation"]
    unchecked = [f for f in findings if f.status == "not_checked"]
    doc = Document()
    doc.add_heading("Протокол проверки документов образовательной программы", 0)
    doc.add_paragraph(header.program)
    doc.add_paragraph(f"Дата: {header.created:%d.%m.%Y %H:%M}")
    doc.add_paragraph(f"Итог: {header.verdict}. {header.totals}")
    doc.add_paragraph(f"Каталог правил: версия {header.catalog_version}.")
    if header.editions:
        doc.add_paragraph("Редакции нормативов: " + "; ".join(header.editions) + ".")

    missing_documents = [*missing_program_documents, *missing_rpd_items(violations)]
    if missing_documents:
        doc.add_heading(MISSING_DOCUMENTS, 1)
        for name in missing_documents:
            doc.add_paragraph(name, "List Bullet")

    if resolved or fixes:
        doc.add_heading("Исправлено в этом запуске", 1)
        for f in resolved:
            _finding(doc, f)
        if fixes:
            doc.add_heading("Внесённые правки", 2)
            for line in fixes:
                doc.add_paragraph(line, "List Bullet")

    groups = by_document(violations)
    if groups:
        doc.add_heading("Сводка по документам", 1)
        table = doc.add_table(rows=1, cols=3)
        table.style = "Table Grid"
        header_cells = table.rows[0].cells
        for cell, title in zip(header_cells, ("Документ", "Ошибки", "Предупреждения"), strict=True):
            cell.text = title
        for name, items in groups.items():
            row = table.add_row().cells
            errors = sum(f.severity == "error" for f in items)
            row[0].text, row[1].text, row[2].text = name, str(errors), str(len(items) - errors)

        doc.add_heading("Не исправлено" if resolved else "Нарушения", 1)
        for name, items in groups.items():
            doc.add_heading(f"{name} ({counts(items)})", 2)
            for f in items:
                _finding(doc, f)

    if unchecked:
        doc.add_heading("Не проверено", 1)
        doc.add_paragraph("Правила, которые проверить не удалось: проверка неполная.")
        for f in order(unchecked):
            doc.add_paragraph(unchecked_line(f), "List Bullet")

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _finding(doc, f: Finding) -> None:
    title = doc.add_paragraph()
    title.add_run(violation_title(f, with_course=False)).bold = True
    if not f.missing_rpds:
        for line in f.message.splitlines():
            if line.strip():
                doc.add_paragraph(line.removeprefix("- "), "List Bullet")
    for e in f.evidence:
        doc.add_paragraph(f"Цитата ({e.document}): «{quote_text(e.quote)}»")
    for opinion in f.opinions:
        doc.add_paragraph(opinion)
    if f.requirement:
        r = f.requirement
        doc.add_paragraph(f"Основание: {r.clause_id} ({r.edition}): «{quote_text(r.quote)}»")
        if source := f.regulation_source:
            _hyperlink(doc.add_paragraph(), source.label, source.source_url)


def _hyperlink(paragraph, label: str, url: str) -> None:
    """Кликабельная внешняя ссылка DOCX, не просто строка с URL."""
    rel = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rel)
    run = OxmlElement("w:r")
    props = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "0563C1")
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    props.extend([color, underline])
    text = OxmlElement("w:t")
    text.text = label
    run.extend([props, text])
    link.append(run)
    paragraph._p.append(link)
