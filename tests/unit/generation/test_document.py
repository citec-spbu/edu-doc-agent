"""Перенос правок изменения в исходный DOCX."""

import io

from docx import Document

from edu_doc_agent.extraction.models import Competence, RPDExtraction, WorkloadRow
from edu_doc_agent.extraction.source import SourceRef
from edu_doc_agent.generation.document import Patch, patch_docx, patched_quote, source_for


def source_docx() -> bytes:
    doc = Document()
    doc.add_paragraph("Трудоемкость в зачетных единицах: 6")
    p = doc.add_paragraph()
    p.add_run("УК-12 ").bold = True
    p.add_run("способен осуществлять поиск информации")
    doc.add_paragraph("ОПК-1 способен применять фундаментальные знания")
    table = doc.add_table(rows=2, cols=4)
    for row, values in zip(
        table.rows, (["Семестр 3", "30", "2", "6"], ["ИТОГО", "30", "2", "6"]), strict=True
    ):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def texts(content: bytes) -> tuple[list[str], list[list[str]]]:
    doc = Document(io.BytesIO(content))
    return [p.text for p in doc.paragraphs], [[c.text for c in r.cells] for r in doc.tables[0].rows]


def test_patches_paragraph_table_row_and_removal() -> None:
    patches = [
        Patch("credits", "set", 6.0, 8, "Трудоемкость в зачетных единицах: 6"),
        Patch("competences/0/code", "set", "УК-12", "УК-1", "| УК-12 способен осуществлять поиск"),
        Patch("workload_table/1/credits", "set", 6.0, 8, "| ИТОГО | 30 | 2 | 6 |"),
        Patch("competences/1", "remove", None, None, "| ОПК-1 способен применять"),
        Patch("competences", "append", None, {"code": "ОПК-2"}, None),
    ]

    result = patch_docx(source_docx(), patches)

    paragraphs, rows = texts(result.content)
    assert paragraphs[0] == "Трудоемкость в зачетных единицах: 8"
    assert paragraphs[1] == "УК-1 способен осуществлять поиск информации"
    assert Document(io.BytesIO(result.content)).paragraphs[1].runs[0].bold  # оформление на месте
    # новый элемент не добавлен — прежний не удаляется: документ не теряет компетенцию
    assert "ОПК-1 способен применять фундаментальные знания" in paragraphs
    assert rows == [["Семестр 3", "30", "2", "6"], ["ИТОГО", "30", "2", "8"]]
    assert result.applied == ["credits", "competences/0/code", "workload_table/1/credits"]
    assert result.manual == [
        "competences: новый элемент добавляется вручную: место в документе не определено",
        "competences/1: элемент заменён другим, а новый не добавлен: удалите старый и добавьте "
        "новый вручную",
    ]


def test_unclear_place_is_left_for_manual_edit() -> None:
    patches = [
        Patch("workload_table/1/lectures", "set", 2, 4, "| ИТОГО | 30 | 2 | 6 |"),
        Patch("goals", "set", "старые цели", "новые цели", "Такого абзаца нет"),
    ]
    patches.append(Patch("workload_table/1/self_study", "set", 30, 31, "| ИТОГО | 30 | 2 | 6 |"))

    result = patch_docx(source_docx(), patches)

    assert result.applied == ["workload_table/1/lectures", "workload_table/1/self_study"]
    assert result.manual == ["goals: место значения в документе не найдено"]
    _, rows = texts(result.content)
    assert rows[1] == ["ИТОГО", "31", "4", "6"]


def test_source_for_path() -> None:
    src = SourceRef(file="a.docx", line=1, quote="| ИТОГО | 30 |")
    title = SourceRef(file="a.docx", line=2, quote="Трудоемкость в зачетных единицах: 6")
    comp = SourceRef(file="a.docx", line=3, quote="| УК-1 способен")
    data = RPDExtraction(
        file="a.docx",
        credits=6,
        sources={"credits": title},
        competences=[Competence(code="УК-1", source=comp)],
        workload_table=[WorkloadRow(is_total=True, credits=6, source=src)],
    )

    assert source_for(data, "credits") == title
    assert source_for(data, "workload_table/0/credits") == src
    assert source_for(data, "competences/0/code") == comp


def test_value_inside_table_cell_text() -> None:
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "УК-12 способен осуществлять поиск"
    table.rows[0].cells[1].text = "УК-12.1 Анализирует задачу"
    out = io.BytesIO()
    doc.save(out)
    quote = "| УК-12 способен осуществлять поиск | УК-12.1 Анализирует задачу |"
    patch = Patch("competences/0/code", "set", "УК-12", "УК-1", quote)

    result = patch_docx(out.getvalue(), [patch])

    cells = [c.text for c in Document(io.BytesIO(result.content)).tables[0].rows[0].cells]
    # код правится там, где он целым словом; «УК-12.1» индикатора не трогается
    assert result.applied == ["competences/0/code"]
    assert cells == ["УК-1 способен осуществлять поиск", "УК-12.1 Анализирует задачу"]


def test_multiline_text_and_already_applied_value() -> None:
    doc = Document()
    doc.add_paragraph("1.1. Цели и задачи")
    doc.add_paragraph("Цель — научить готовить борщ.")
    doc.add_paragraph("Задачи — варить и солить.")
    doc.add_paragraph("1.2. Пререквизиты")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "УК-12 способен"
    table.rows[0].cells[1].text = "знает: поиск"
    out = io.BytesIO()
    doc.save(out)
    old_goals = "Цель — научить готовить борщ.\nЗадачи — варить и солить."
    row = "| УК-12 способен | знает: поиск |"
    patches = [
        Patch("goals", "set", old_goals, "Цель — изучить машинное обучение.", "Цель"),
        Patch("competences/0/code", "set", "УК-12", "УК-1", row),
        # результат обучения ссылается на тот же код в той же строке: уже внесено
        Patch("learning_outcomes/0/competence_codes/0", "set", "УК-12", "УК-1", row),
    ]

    result = patch_docx(out.getvalue(), patches)

    fixed = Document(io.BytesIO(result.content))
    assert [p.text for p in fixed.paragraphs] == [
        "1.1. Цели и задачи",
        "Цель — изучить машинное обучение.",
        "1.2. Пререквизиты",
    ]
    assert fixed.tables[0].rows[0].cells[0].text == "УК-1 способен"
    assert result.manual == []


def profiles_docx() -> bytes:
    """Одинаковые строки трудоёмкости в двух профилях."""
    doc = Document()
    table = doc.add_table(rows=0, cols=3)
    for profile in ("СТАНДАРТ", "ТОП"):
        table.add_row().cells[0].text = profile
        cells = table.add_row().cells
        cells[0].text, cells[1].text, cells[2].text = "Лекции", "34", "45"
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def test_same_row_in_two_profiles_is_patched_by_its_position() -> None:
    quote = "| Лекции | 34 | 45 |"
    second = Patch("workload_table/3/lectures", "set", 34, 33, quote, occurrence=(1, 2))

    result = patch_docx(profiles_docx(), [second])

    rows = [[c.text for c in r.cells] for r in Document(io.BytesIO(result.content)).tables[0].rows]
    assert [r[1] for r in rows if r[0] == "Лекции"] == ["34", "33"]  # изменён ТОП
    # место строки неизвестно или не совпадает с документом — правка вручную, а не первая строка
    for occurrence in (None, (1, 3)):
        unknown = Patch("workload_table/3/lectures", "set", 34, 33, quote, occurrence=occurrence)
        result = patch_docx(profiles_docx(), [unknown])
        assert result.applied == []
        assert result.manual == [
            "workload_table/3/lectures: место значения неоднозначно: одинаковых строк в "
            "документе — 2"
        ]


def competences_docx() -> bytes:
    doc = Document()
    table = doc.add_table(rows=0, cols=3)
    for number, code, name in (("1", "УК-1", "способен к поиску"), ("2", "ОПК-1", "способен")):
        cells = table.add_row().cells
        cells[0].text, cells[1].text, cells[2].text = number, code, name
    doc.add_paragraph("Знать: основы физики")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def test_new_items_copy_the_last_row_with_their_values() -> None:
    template = {"code": "ОПК-1", "name": "способен", "source": {"file": "a.docx"}}
    quote = "| 2 | ОПК-1 | способен |"
    patches = [
        Patch("competences/2", "append", template, {"code": "ОПК-2", "name": "умеет"}, quote),
        Patch("competences/3", "append", template, {"code": "ПК-1", "name": "знает"}, quote),
    ]

    result = patch_docx(competences_docx(), patches)

    rows = [[c.text for c in r.cells] for r in Document(io.BytesIO(result.content)).tables[0].rows]
    # номер строки — данные образца, а не нового элемента: ячейка очищена
    assert rows == [
        ["1", "УК-1", "способен к поиску"],
        ["2", "ОПК-1", "способен"],
        ["", "ОПК-2", "умеет"],
        ["", "ПК-1", "знает"],
    ]
    assert result.applied == ["competences/2", "competences/3"]


def test_new_item_after_a_paragraph_and_unclear_template() -> None:
    template = {"kind": "знает", "text": "основы физики"}
    outcome = Patch(
        "learning_outcomes/1",
        "append",
        template,
        {"kind": "знает", "text": "основы оптики"},
        "Знать: основы физики",
    )

    result = patch_docx(competences_docx(), [outcome])

    paragraphs = [p.text for p in Document(io.BytesIO(result.content)).paragraphs]
    assert paragraphs == ["Знать: основы физики", "Знать: основы оптики"]
    # одно значение образца становится разными значениями — место в строке не определить
    doc = Document()
    cells = doc.add_table(rows=1, cols=2).rows[0].cells
    cells[0].text = cells[1].text = "34"
    out = io.BytesIO()
    doc.save(out)
    twice = {"lectures": 34, "self_study": 34}
    unclear = Patch(
        "workload_table/1", "append", twice, {"lectures": 33, "self_study": 35}, "| 34 | 34 |"
    )
    result = patch_docx(out.getvalue(), [unclear])
    assert result.manual == [
        "workload_table/1: значения строки-образца неоднозначны: добавьте элемент вручную"
    ]


def test_section_is_inserted_after_its_neighbour() -> None:
    from edu_doc_agent.generation.document import section_place

    text = "# 1. Цели\n\nОсвоить физику.\n\n## 1.1 Задачи\n\nЗадачи.\n\n# 2. Литература\n\nКнига."

    assert section_place(text, "Цели") == (8, 1, "1. Цели")  # перед «2. Литература»
    assert section_place(text, "2. ЛИТЕРАТУРА") == (11, 1, "2. Литература")  # в конец
    assert section_place(text, None) == (11, 1, None)
    # нумерованный раздел — после предыдущего по номеру, а не после указанного родителя
    assert section_place(text, "1. Цели", "1.2 Методы") == (8, 2, "1.1 Задачи")
    assert section_place(text, "Оценочные средства").startswith(
        "нет раздела «Оценочные средства» (разделы документа: «1. Цели»; «1.1 Задачи»"
    )


def sections_docx() -> bytes:
    doc = Document()
    doc.add_heading("1. Цели", level=1)
    doc.add_paragraph("Освоить физику.")
    doc.add_heading("2. Литература", level=1)
    doc.add_paragraph("Книга.")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def test_new_section_copies_heading_and_text_style() -> None:
    section = {"title": "Оценочные средства", "text": "Контрольная работа.\nЭкзамен."}
    middle = Patch("раздел", "add_section", "Цели", section, "2. Литература")
    end = Patch("раздел 2", "add_section", "2. Литература", {**section, "title": "Кадры"}, None)

    result = patch_docx(sections_docx(), [middle, end])

    doc = Document(io.BytesIO(result.content))
    assert [(p.style.name, p.text) for p in doc.paragraphs] == [
        ("Heading 1", "1. Цели"),
        ("Normal", "Освоить физику."),
        ("Heading 1", "Оценочные средства"),
        ("Normal", "Контрольная работа."),
        ("Normal", "Экзамен."),
        ("Heading 1", "2. Литература"),
        ("Normal", "Книга."),
        ("Heading 1", "Кадры"),
        ("Normal", "Контрольная работа."),
        ("Normal", "Экзамен."),
    ]
    assert result.applied == ["раздел", "раздел 2"]
    missing = patch_docx(sections_docx(), [Patch("р", "add_section", "Нет такого", section, None)])
    assert missing.manual == ["р: заголовок «Нет такого» в документе не найден"]


def test_copied_row_drops_the_template_hyperlink() -> None:
    from docx.opc.constants import RELATIONSHIP_TYPE
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    doc = Document()
    cells = doc.add_table(rows=1, cols=2).rows[0].cells
    cells[0].text = "Лепихин Тимур"
    paragraph = cells[1].paragraphs[0]
    link = OxmlElement("w:hyperlink")
    link.set(
        qn("r:id"),
        paragraph.part.relate_to("mailto:t@spbu.ru", RELATIONSHIP_TYPE.HYPERLINK, is_external=True),
    )
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "t@spbu.ru"
    run.append(text)
    link.append(run)
    paragraph._p.append(link)
    out = io.BytesIO()
    doc.save(out)
    template = {"name": "Лепихин Тимур", "contacts": "t@spbu.ru"}
    new = {"name": "Петрова Анна", "contacts": "a@spbu.ru"}

    result = patch_docx(
        out.getvalue(),
        [Patch("developers/1", "append", template, new, "| Лепихин Тимур | t@spbu.ru |")],
    )

    rows = [[c.text for c in r.cells] for r in Document(io.BytesIO(result.content)).tables[0].rows]
    assert rows[-1] == ["Петрова Анна", "a@spbu.ru"]


def test_value_is_replaced_as_a_whole_word_only() -> None:
    doc = Document()
    doc.add_paragraph("Трудоемкость дисциплины: 3 зачетные единицы, 108 часов, из них 36 часов.")
    cells = doc.add_table(rows=1, cols=1).rows[0].cells
    cells[0].text = "УК-1 Способен к поиску; индикатор УК-1.1"
    doc.add_paragraph("6 з.е., 6 недель")
    out = io.BytesIO()
    doc.save(out)
    quote = "Трудоемкость дисциплины: 3 зачетные единицы, 108 часов, из них 36 часов."
    patches = [
        Patch("credits", "set", 3, 4, quote),
        Patch(
            "competences/0/code",
            "set",
            "УК-1",
            "УК-2",
            "| УК-1 Способен к поиску; индикатор УК-1.1 |",
        ),
        Patch("practice/weeks", "set", 6, 4, "6 з.е., 6 недель"),
    ]

    result = patch_docx(out.getvalue(), patches)

    new = Document(io.BytesIO(result.content))
    assert new.paragraphs[0].text == (
        "Трудоемкость дисциплины: 4 зачетные единицы, 108 часов, из них 36 часов."
    )
    assert new.tables[0].rows[0].cells[0].text == "УК-2 Способен к поиску; индикатор УК-1.1"
    # «6» встречается дважды — какое менять, не определить: вручную, а не первое попавшееся
    assert new.paragraphs[1].text == "6 з.е., 6 недель"
    assert result.manual == [
        "practice/weeks: прежнее значение встречается в этом месте несколько раз: замените вручную"
    ]
    assert patched_quote(patches[0]) == (
        "Трудоемкость дисциплины: 4 зачетные единицы, 108 часов, из них 36 часов."
    )


def test_replacement_already_shown_by_other_patches_is_not_manual() -> None:
    """Код в перечне результатов обучения своего места не имеет: его замену показывает правка
    кода в перечне компетенций. Замена, прежнее значение которой осталось, — вручную."""
    patches = [
        Patch("competences/0/code", "set", "УК-12", "УК-1", "| УК-12 способен осуществлять поиск"),
        Patch("learning_outcomes/0/competence_codes", "set", ["УК-12"], ["УК-1"], None),
        Patch("learning_outcomes/1/competence_codes", "set", ["ОПК-1"], ["ОПК-2"], None),
    ]

    result = patch_docx(source_docx(), patches)

    assert "learning_outcomes/0/competence_codes" in result.applied
    assert [m.split(": ")[0] for m in result.manual] == ["learning_outcomes/1/competence_codes"]
