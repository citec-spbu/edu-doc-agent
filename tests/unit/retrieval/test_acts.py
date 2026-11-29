"""Федеральные акты из ГАРАНТа: закон по частям статей, приказ по пунктам (синтетические блоки)."""

from edu_doc_agent.parsing.models import Block, BlockKind, ParsedDocument
from edu_doc_agent.retrieval.corpus import garant
from edu_doc_agent.retrieval.corpus.acts import chunk_act
from edu_doc_agent.retrieval.corpus.chunker import apply_overrides
from edu_doc_agent.retrieval.corpus.models import DocumentInfo, Overrides

P, H, T = BlockKind.PARAGRAPH, BlockKind.HEADING, BlockKind.TABLE


def para(text: str, kind: BlockKind = P) -> Block:
    return Block(kind, text)


def frame(*lines: str) -> Block:
    """Рамка ГАРАНТа: таблица в одну колонку (вторая пустая)."""
    return Block(T, "", rows=[[line, ""] for line in lines])


def note(text: str, act: str) -> Block:
    full = f"Информация об изменениях: {text} - {act}"
    return frame(full, full, act, "См. предыдущую редакцию")


EDITIONS = Block(
    T,
    "",
    rows=[
        ["С изменениями и дополнениями от:"],
        ["С из2м мена… перемешанный слой"],
        ["7 мая 2013 г., 2 декабря 2019 г., 4 августа 2026 г."],
    ],
)

LAW = ParsedDocument(
    source="law.pdf",
    blocks=[
        para('Федеральный закон от 1 января 2000 г. N 1-ФЗ "О синтетике"', H),
        para("(с изменениями и дополнениями)", H),
        para("С изменениями и дополнениями от:", H),
        EDITIONS,
        para("Принят Государственной Думой 1 декабря 1999 года", H),
        frame("ГАРАНТ: См. Сравнительный анализ", "ГАРАНТ: См. Сравнительный анализ"),
        para("Глава 1. Общие положения", H),
        para("Статья 1. Основные понятия ГАРАНТ: См. комментарии к статье 1"),
        para("Для целей настоящего закона применяются следующие понятия:"),
        para("1) программа - комплекс характеристик;"),
        note("Пункт 2 изменен с 1 июля 2020 г.", "Федеральный закон от 2 декабря 2019 г. № 9-ФЗ"),
        para("См. предыдущую редакцию"),
        para("2) практика - вид учебной деятельности;"),
        para("3) утратил силу с 5 мая 2020 г. - Федеральный закон от 24 апреля 2020 г. № 7-ФЗ"),
        para("Статья 2. Общие требования к реализации образовательных"),
        para("программ"),
        para("1. Программы реализуются самостоятельно и в сетевой форме."),
        para("2. Используются различные технологии. 3. Практика может быть организована:"),
        para("1) в организации;"),
        note(
            "Пункт 2 изменен с 28 февраля 2023 г.", "Федеральный закон от 17 февраля 2023 г. № 2-ФЗ"
        ),
        para("2) в профильной организации."),
        note(
            "Часть 4 изменена с 1 сентября 2021 г.",
            "Федеральный закон от 30 декабря 2020 г. № 5-ФЗ",
        ),
        para("4. Количество зачетных единиц устанавливается стандартом."),
        para("5. Утратила силу с 1 мая 2024 г. - Федеральный закон от 14 апреля 2023 г. № 4-ФЗ"),
        para("Статья 3. Утратила силу."),
        para("1. Текст утратившей силу статьи."),
        para("──────────────────────────────"),
        para("1 Сноска в конце документа."),
    ],
)


def info(doc_id: str, edition: str = "1") -> DocumentInfo:
    return DocumentInfo(
        doc_id=doc_id, doc_type="federal_act", title=doc_id, edition=edition, source_file="x.pdf"
    )


def test_law_is_cut_into_article_parts_and_items() -> None:
    doc = chunk_act(LAW, info("1-fz"), "law")
    by_id = {f.id: f for f in doc.fragments}
    assert list(by_id) == [
        "1-fz:ст.1",
        "1-fz:ст.1:п.1",
        "1-fz:ст.1:п.2",
        "1-fz:ст.2:ч.1",
        "1-fz:ст.2:ч.2",
        "1-fz:ст.2:ч.3",  # приклеенная к ч. 2 часть отделена
        "1-fz:ст.2:ч.4",
    ]  # утратившие силу пункт 3, часть 5 и статья 3 не берутся, сноски тоже
    assert doc.warnings == []
    item = by_id["1-fz:ст.1:п.2"]
    assert item.text == "2) практика - вид учебной деятельности;"
    assert item.context == "Для целей настоящего закона применяются следующие понятия:"
    assert item.path == "Глава 1. Общие положения › Статья 1. Основные понятия › п. 2"
    part = by_id["1-fz:ст.2:ч.3"]
    assert part.number == "ст.2:ч.3"
    assert part.path.endswith(
        "Статья 2. Общие требования к реализации образовательных программ › ч. 3"
    )
    assert (
        part.text
        == "3. Практика может быть организована:\n1) в организации;\n2) в профильной организации."
    )
    assert all("ГАРАНТ" not in f.text and "См." not in f.text for f in doc.fragments)


def test_law_change_notes_bind_to_parts_and_items() -> None:
    by_id = {f.id: f for f in chunk_act(LAW, info("1-fz"), "law").fragments}
    assert [n.act for n in by_id["1-fz:ст.1:п.2"].changed_by] == [
        "Федеральный закон от 2 декабря 2019 г. № 9-ФЗ"
    ]
    # «Пункт 2 изменен» внутри части 3 — изменение части
    assert [n.since for n in by_id["1-fz:ст.2:ч.3"].changed_by] == ["с 28 февраля 2023 г."]
    assert [n.act for n in by_id["1-fz:ст.2:ч.4"].changed_by] == [
        "Федеральный закон от 30 декабря 2020 г. № 5-ФЗ"
    ]
    assert by_id["1-fz:ст.2:ч.1"].changed_by == []


def test_act_requisites_from_garant_head() -> None:
    found = garant.act_requisites(LAW)
    assert found["title"] == 'Федеральный закон от 1 января 2000 г. N 1-ФЗ "О синтетике"'
    assert found["edition"] == "1-ФЗ ред. от 04.08.2026"  # последняя дата изменений
    plain = ParsedDocument(source="x", blocks=[para('Приказ от 5 мая 2020 г. N 7 "О порядке"')])
    assert garant.act_requisites(plain)["edition"] == "7 от 05.05.2020"


ORDER = ParsedDocument(
    source="order.pdf",
    blocks=[
        para('Приказ Министерства от 6 апреля 2021 г. N 245 "Об утверждении Порядка"', H),
        para("С изменениями и дополнениями от:", H),
        EDITIONS,
        para("1.Утвердить прилагаемый Порядок."),
        para("2. Признать утратившим силу приказ от 5 апреля 2017 г. N 301."),
        para("Министр И.О. Фамилия"),
        para("Приложение", H),
        para("УТВЕРЖДЕН", H),
        para("приказом Министерства"),
        para("от 6 апреля 2021 г. N 245", H),
        para("Порядок организации синтетической деятельности", H),
        para("С изменениями и дополнениями от:", H),
        EDITIONS,
        para("I. Общие положения", H),
        para("1. Настоящий порядок является обязательным для организаций."),
        para("2. Особенности устанавливаются стандартами."),
        para("II. Организация деятельности", H),
        para("3. Программы реализуются по направлениям подготовки:"),
        para("по направлению подготовки одну программу;"),
        note(
            "Приложение дополнено пунктом 3(1) с 7 апреля 2023 г.",
            "Приказ Минобрнауки России от 2 марта 2023 г. № 244",
        ),
        para("3(1). Обучающиеся вправе выбирать дисциплины."),
        note(
            "Приложение дополнено сноской 11.1",
            "Приказ Минобрнауки России от 2 марта 2023 г. № 244",
        ),
        para("4. Утратил силу."),
        para("5. Величина зачетной единицы устанавливается организацией."),
        para("──────────────────────────────"),
        para("1 Часть 6 статьи 79 Федерального закона."),
        para("Приложение N 2", H),
        para("Примерная форма договора", H),
        para("1. Предмет договора"),
    ],
)


def test_order_is_cut_into_points_of_the_approved_document() -> None:
    doc = chunk_act(ORDER, info("order-245"), "order")
    by_id = {f.id: f for f in doc.fragments}
    assert list(by_id) == [
        "order-245:1",
        "order-245:2",
        "order-245:3",
        "order-245:3(1)",
        "order-245:5",
    ]  # текст приказа, утративший силу пункт 4, сноски и форма договора — не берутся
    assert (
        by_id["order-245:1"].text == "1. Настоящий порядок является обязательным для организаций."
    )
    assert by_id["order-245:3"].text.endswith("по направлению подготовки одну программу;")
    assert by_id["order-245:3"].path == (
        "Порядок организации синтетической деятельности › II. Организация деятельности › п. 3"
    )
    assert [n.since for n in by_id["order-245:3(1)"].changed_by] == ["с 7 апреля 2023 г."]
    assert by_id["order-245:5"].changed_by == []  # отметка о сноске ни к чему не относится


def test_order_without_approved_document_is_an_error() -> None:
    doc = chunk_act(ParsedDocument(source="x", blocks=[para("1. Утвердить.")]), info("x"), "order")
    assert doc.fragments == [] and any(w.startswith("ОШИБКА") for w in doc.warnings)


LIST = ParsedDocument(
    source="list.pdf",
    blocks=[
        para('Приказ Министерства от 12 сентября 2013 г. N 1061 "Об утверждении перечней"', H),
        para("ГАРАНТ: Настоящий документ признан утратившим силу с 1 сентября 2027 г."),
        para("1. Утвердить перечни."),
        para("Приложение N 1", H),
        para("Перечень направлений подготовки высшего образования - бакалавриата"),
        para("(утв. приказом Министерства от 12 сентября 2013 г. N 1061)", H),
        Block(
            T,
            "",
            rows=[
                ["Коды", "Наименования направлений", "Квалификация"],
                ["02.00.00", "КОМПЬЮТЕРНЫЕ И ИНФОРМАЦИОННЫЕ НАУКИ", ""],
                ["02.03.01", "Математика и компьютерные\nнауки", "Бакалавр"],
                ["02.03.02", "Фундаментальная информатика", "Бакалавр"],
            ],
        ),
        para("09.00.00 ИНФОРМАТИКА И ВЫЧИСЛИТЕЛЬНАЯ ТЕХНИКА"),
        # строка, не узнанная как строка таблицы: квалификация посреди названия
        para("09.03.03 Прикладная Бакалавр"),
        para("информатика"),
        para("53.03.01 Музыкальное искусство эстрады Концертный исполнитель."),
        para("Артист ансамбля"),
        para("Приложение N 2", H),
        para("Перечень направлений подготовки высшего образования - магистратуры"),
        Block(T, "", rows=[["02.04.02", "Фундаментальная информатика", "Магистр"]]),
    ],
)


def test_list_rows_become_directions_with_group_and_qualification() -> None:
    doc = chunk_act(LIST, info("order-1061"), "list")
    by_id = {f.id: f for f in doc.fragments}
    assert list(by_id) == [
        "order-1061:02.03.01",
        "order-1061:02.03.02",
        "order-1061:09.03.03",
        "order-1061:53.03.01",
        "order-1061:02.04.02",
    ]  # строки укрупнённых групп — не фрагменты, а `category`
    first = by_id["order-1061:02.03.01"]
    assert (first.kind, first.number, first.codes) == ("direction", "02.03.01", ["02.03.01"])
    assert first.text == "02.03.01 Математика и компьютерные науки\nКвалификация: Бакалавр"
    assert first.category == "02.00.00 КОМПЬЮТЕРНЫЕ И ИНФОРМАЦИОННЫЕ НАУКИ"
    assert first.path == (
        "Перечень направлений подготовки высшего образования - бакалавриата"
        " › 02.00.00 КОМПЬЮТЕРНЫЕ И ИНФОРМАЦИОННЫЕ НАУКИ"
    )
    loose = by_id["order-1061:09.03.03"]
    assert loose.text == "09.03.03 Прикладная информатика\nКвалификация: Бакалавр"
    assert loose.category == "09.00.00 ИНФОРМАТИКА И ВЫЧИСЛИТЕЛЬНАЯ ТЕХНИКА"
    # квалификацию не отделить — строка целиком, без подписи, с предупреждением
    assert by_id["order-1061:53.03.01"].text == (
        "53.03.01 Музыкальное искусство эстрады Концертный исполнитель. Артист ансамбля"
    )
    assert doc.warnings == ["53.03.01: квалификация не отделена от названия"]
    master = by_id["order-1061:02.04.02"]
    assert master.path.startswith("Перечень направлений подготовки высшего образования - магистр")
    assert master.text.endswith("Квалификация: Магистр")


def test_list_requisites_note_expiry() -> None:
    found = garant.act_requisites(LIST)
    assert found["approval_act"] == (
        'Приказ Министерства от 12 сентября 2013 г. N 1061 "Об утверждении перечней"'
        "; утрачивает силу с 01.09.2027"
    )


def test_list_without_rows_is_an_error() -> None:
    doc = chunk_act(ParsedDocument(source="x", blocks=[para("1. Утвердить.")]), info("x"), "list")
    assert doc.fragments == [] and doc.warnings[0].startswith("ОШИБКА")


def test_overrides_apply_to_whole_law_parts() -> None:
    doc = chunk_act(LAW, info("1-fz"), "law")
    long_text = "Длинная часть. " * 200  # больше MAX_PART_CHARS: после правки снова части
    fixed = apply_overrides(
        doc,
        Overrides(
            replace={"1-fz:ст.2:ч.1": long_text, "1-fz:ст.1:п.1": {"path": "Новый путь"}},
            drop=["1-fz:ст.2:ч.4"],
        ),
    )
    ids = [f.id for f in fixed.fragments]
    assert "1-fz:ст.2:ч.4" not in ids
    parts = [f for f in fixed.fragments if f.id == "1-fz:ст.2:ч.1"]
    assert len(parts) > 1 and [p.part for p in parts] == list(range(len(parts)))
    assert "".join(p.text for p in parts) == long_text
    item = next(f for f in fixed.fragments if f.id == "1-fz:ст.1:п.1")
    assert (item.path, item.text) == ("Новый путь", "1) программа - комплекс характеристик;")
    assert apply_overrides(doc, None) is doc


def test_list_row_with_empty_qualification_cell_is_reported() -> None:
    blocks = [
        para("Перечень специальностей высшего образования - специалитета"),
        Block(T, "", rows=[["31.05.03", "Стоматология", "Врач"], ["31.05.04", "Остеопатия", ""]]),
    ]
    doc = chunk_act(ParsedDocument(source="x", blocks=blocks), info("order-1061"), "list")
    assert [f.text for f in doc.fragments] == [
        "31.05.03 Стоматология\nКвалификация: Врач",
        "31.05.04 Остеопатия",
    ]
    assert doc.warnings == ["31.05.04: квалификация не найдена в таблице"]


def test_overrides_of_article_intro_update_items_context() -> None:
    doc = chunk_act(LAW, info("1-fz"), "law")
    intro = "Для целей настоящего закона применяются следующие понятия:"
    assert next(f for f in doc.fragments if f.id == "1-fz:ст.1:п.2").context == intro

    def context(overrides: Overrides) -> str:
        fixed = apply_overrides(doc, overrides)
        return next(f for f in fixed.fragments if f.id == "1-fz:ст.1:п.2").context

    assert context(Overrides(replace={"1-fz:ст.1": "Исправленное введение:"})) == (
        "Исправленное введение:"
    )
    assert context(Overrides(drop=["1-fz:ст.1"])) == ""  # введение убрано — контекста нет
    assert context(Overrides(replace={"1-fz:ст.2:ч.1": "1. Другое."})) == intro


def test_duplicate_id_from_overrides_is_a_build_error() -> None:
    doc = chunk_act(LAW, info("1-fz"), "law")
    extra = {"id": "1-fz:ст.2:ч.1", "kind": "clause", "number": "ст.2:ч.1", "path": "п",
             "text": "1. Дубль."}  # fmt: skip
    fixed = apply_overrides(doc, Overrides(add=[extra]))
    assert fixed.warnings[-1] == "ОШИБКА: повторяющиеся id фрагментов: 1-fz:ст.2:ч.1"
