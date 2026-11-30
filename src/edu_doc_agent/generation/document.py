"""Исправленный документ: правки изменения переносятся в исходный DOCX (ADR-0003, «Генерация»).

Новый документ собирается из исходного файла, а не из шаблона: структура, оформление и
нетронутый текст остаются как были. Место правки находит цитата источника значения
(`SourceRef.quote` из извлечения): абзац или строка таблицы. Правку, место которой однозначно
не найдено, код не угадывает: она попадает в список «внести вручную».
"""

import io
import re
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table, _Row
from docx.text.paragraph import Paragraph
from pydantic import BaseModel

from edu_doc_agent.extraction.llm_extract import normalize
from edu_doc_agent.extraction.source import SourceRef

_PATH_PART = re.compile(r"^\d+$")
REPLACED = "элемент заменён другим, а новый не добавлен: удалите старый и добавьте новый вручную"
_KEPT = "место в документе общее с элементом, который остаётся: удалите вручную"


@dataclass(frozen=True)
class Patch:
    label: str  # что правится, для пользователя: «credits», «competences/5»
    op: str  # set / remove / append
    old: Any
    new: Any
    quote: str | None  # фрагмент документа со значением
    reason: str | None = None  # правка не переносится: почему её вносить вручную
    # какая по счёту из одинаковых строк текста документа (с 0) и сколько их: одинаковые
    # строки бывают в разных профилях, первое совпадение — не обязательно нужное
    occurrence: tuple[int, int] | None = None
    line: int | None = None  # строка цитаты в тексте документа (`SourceRef.line`)
    target: str | None = None  # у добавления: путь нового элемента в данных после правок


@dataclass
class PatchResult:
    content: bytes
    applied: list[str]
    manual: list[str]  # правки, которые нужно внести в документ вручную, с причиной


def source_for(data: BaseModel, path: str) -> SourceRef | None:
    """Источник значения по пути правки: ближайший `source` по пути или `sources[поле]`."""
    parts = path.split("/")
    sources = getattr(data, "sources", None)
    found = sources.get(parts[0]) if isinstance(sources, dict) else None
    value: Any = data
    for part in parts:
        try:
            value = value[int(part)] if _PATH_PART.match(part) else getattr(value, part)
        except (AttributeError, IndexError, KeyError, TypeError):
            break
        source = getattr(value, "source", None)
        if isinstance(source, SourceRef):
            found = source
    return found


def _text(value: Any) -> list[str]:
    """Варианты записи значения в документе: 6.0 → «6»; 4.5 → «4.5», «4,5»."""
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, int | float):
        text = f"{value:g}"
        return [text, text.replace(".", ",")] if "." in text else [text]
    return [str(value)] if isinstance(value, str) and value.strip() else []


def _paragraphs(doc) -> Iterator[Paragraph]:
    yield from doc.paragraphs
    for table in _tables(doc):
        for row in table.rows:
            for cell in _cells(row):
                yield from cell.paragraphs


def _tables(container) -> Iterator[Table]:
    for table in container.tables:
        yield table
        for row in table.rows:
            for cell in _cells(row):
                yield from _tables(cell)


def _cells(row: _Row) -> list:
    """Ячейки строки без повторов объединённых ячеек."""
    out, seen = [], set()
    for cell in row.cells:
        if id(cell._tc) not in seen:
            seen.add(id(cell._tc))
            out.append(cell)
    return out


def _row_cells(quote: str) -> list[str] | None:
    """Ячейки строки таблицы из цитаты Markdown «| ИТОГО | 56 | | 2 |»."""
    if not quote.lstrip().startswith("|"):
        return None
    return [normalize(c) for c in quote.strip().strip("|").split("|")]


def _find_rows(doc, cells: list[str]) -> list[_Row]:
    want = [c for c in cells if c]
    return [
        row
        for table in _tables(doc)
        for row in table.rows
        if [c for c in (normalize(c.text) for c in _cells(row)) if c] == want
    ]


def _find_paragraphs(doc, quote: str) -> list[Paragraph]:
    """Абзацы с цитатой: совпадающие целиком, а если таких нет — содержащие её."""
    needle = normalize(quote.strip().strip("|"))
    if not needle:
        return []
    paragraphs = list(_paragraphs(doc))
    exact = [p for p in paragraphs if normalize(p.text) == needle]
    return exact or [p for p in paragraphs if needle in normalize(p.text)]


def _choose[T](places: list[T], occurrence: tuple[int, int] | None) -> T | str:
    """Место правки среди совпадений цитаты: единственное или то, что по счёту совпадает с
    местом строки в тексте документа. Иначе — причина внести вручную, а не первое попавшееся."""
    if len(places) == 1:
        return places[0]
    if not places:
        return "место значения в документе не найдено"
    if occurrence is not None and occurrence[1] == len(places):
        return places[occurrence[0]]
    return f"место значения неоднозначно: одинаковых строк в документе — {len(places)}"


_AMBIGUOUS = "прежнее значение встречается в этом месте несколько раз: замените вручную"


def _tokens(value: str, text: str) -> list[re.Match[str]]:
    """Вхождения `value` целым словом: «3» — не в «36», «УК-1» — не в «УК-12» и «УК-1.1»."""
    return list(re.finditer(rf"(?<![\w.-]){re.escape(value)}(?![\w-]|\.\d)", text))


def _token(value: str, text: str) -> bool:
    """`value` в тексте целым словом: «УК-12» — да в «УК-12 способен», нет в «УК-12.1»."""
    return bool(_tokens(value, text))


def _sub_once(text: str, old: str, new: str) -> str | None:
    """Единственное вхождение `old` целым словом → `new`; None — вхождений нет или несколько."""
    found = _tokens(old, text)
    if len(found) != 1:
        return None
    return text[: found[0].start()] + new + text[found[0].end() :]


def _replace(paragraph: Paragraph, old: str, new: str) -> bool:
    """Единственное вхождение `old` в абзаце целым словом → `new`; оформление прогона
    сохраняется, если значение целиком в одном прогоне. Несколько вхождений — не заменяется."""
    if len(_tokens(old, paragraph.text)) != 1:
        return False
    for run in paragraph.runs:
        if (text := _sub_once(run.text, old, new)) is not None:
            run.text = text
            return True
    runs = paragraph.runs  # значение разбито на несколько прогонов
    runs[0].text = _sub_once(paragraph.text, old, new) or paragraph.text
    for run in runs[1:]:
        run.text = ""
    return True


def _element(place: _Row | Paragraph | list[Paragraph]):
    if isinstance(place, list):
        return place[0]._p
    return place._tr if isinstance(place, _Row) else place._p


def _delete(element) -> None:
    element.getparent().remove(element)


def _lines(text: str) -> list[str]:
    return [normalize(line) for line in text.splitlines() if line.strip()]


def _find_blocks(doc, text: str) -> list[list[Paragraph]]:
    """Подряд идущие абзацы, которые в точности составляют многострочный текст (раздел целей)."""
    lines = _lines(text)
    body = [p for p in doc.paragraphs if p.text.strip()]
    return [
        body[i : i + len(lines)]
        for i in range(len(body) - len(lines) + 1)
        if [normalize(p.text) for p in body[i : i + len(lines)]] == lines
    ]


def _locate(doc, patch: Patch) -> _Row | Paragraph | list[Paragraph] | str:
    """Место правки в документе или причина, почему его нет."""
    if patch.reason:
        return patch.reason
    if patch.op == "set" and isinstance(patch.old, str) and len(_lines(patch.old)) > 1:
        blocks = _find_blocks(doc, patch.old)
        if not blocks:
            return "многострочный текст в документе не совпадает с данными: замените вручную"
        return blocks[0] if len(blocks) == 1 else "многострочный текст встречается несколько раз"
    if patch.op == "add_section":
        return patch.reason or ""  # место ищет `_add_section` при вставке
    if not patch.quote:
        if patch.op == "append":  # списка нет или у элементов нет места в документе
            return "новый элемент добавляется вручную: место в документе не определено"
        return "в данных нет места значения в документе"
    cells = _row_cells(patch.quote)
    rows = _find_rows(doc, cells) if cells else []
    if rows:
        return _choose(rows, patch.occurrence)
    return _choose(_find_paragraphs(doc, patch.quote), patch.occurrence)


def _write_block(block: list[Paragraph], text: str) -> None:
    """Новый текст вместо абзацев: первый абзац сохраняет оформление, лишние удаляются,
    недостающие добавляются копией первого."""
    lines = [line for line in text.splitlines() if line.strip()] or [""]
    first = block[0]
    _set(first, lines[0])
    anchor = first._p
    for line in lines[1:]:
        copy = deepcopy(first._p)
        anchor.addnext(copy)
        anchor = copy
        _set(Paragraph(copy, first._parent), line)
    for paragraph in block[1:]:
        _delete(paragraph._p)


def _set(paragraph: Paragraph, text: str) -> None:
    """Весь текст абзаца — `text` в оформлении первого прогона. Гиперссылки (их прогонов нет в
    `paragraph.runs`) удаляются, иначе их текст остался бы рядом с новым."""
    for link in paragraph._p.findall(qn("w:hyperlink")):
        paragraph._p.remove(link)
    runs = paragraph.runs
    if not runs:
        paragraph.add_run(text)
        return
    runs[0].text = text
    for run in runs[1:]:
        run.text = ""


def _apply(place: _Row | Paragraph | list[Paragraph], patch: Patch) -> str | None:
    """Правка на найденном месте; None — перенесена, иначе причина, почему нужно вручную."""
    if isinstance(place, list):
        _write_block(place, str(patch.new))
        return None
    row = place if isinstance(place, _Row) else None
    paragraph = place if isinstance(place, Paragraph) else None
    if patch.op == "remove":
        _delete(row._tr if row is not None else paragraph._p)
        return None
    olds, new = _text(patch.old), _text(patch.new)
    if not olds or not new:
        return "значение сложного вида переносится вручную"
    if row is not None:
        cells = _cells(row)
        hits = [c for c in cells if c.text.strip() in olds]
        if hits and (len(hits) == 1 or patch.label.endswith("credits")):
            cell = hits[-1]  # з.е. — последний столбец строки таблицы трудоёмкости
            return (
                None if _replace(cell.paragraphs[0], cell.text.strip(), new[0]) else "не заменено"
            )
        # значение — часть текста ячейки («УК-12 способен …»): ячейка, где оно одно целым
        # словом (не «УК-12.1» индикатора)
        within = [(c, p, o) for c in cells for p in c.paragraphs for o in olds if _token(o, p.text)]
        if len({id(c._tc) for c, _, _ in within}) == 1 and not hits:
            _, paragraph, old = within[0]
            return None if _replace(paragraph, old, new[0]) else _AMBIGUOUS
        if not within and any(_token(new[0], c.text) for c in cells):
            return None  # уже внесено другой правкой: тот же код в той же строке
        return "значение в строке таблицы не определяется однозначно"
    if any(len(_tokens(old, paragraph.text)) > 1 for old in olds):
        return _AMBIGUOUS
    for old in olds:
        if _replace(paragraph, old, new[0]):
            return None
    if _token(new[0], paragraph.text):
        return None  # уже внесено другой правкой
    return "прежнее значение в найденном месте документа не найдено"


def patched_quote(patch: Patch) -> str | None:
    """Цитата места после замены значения, как `_replace` меняет абзац: единственное
    вхождение прежнего значения целым словом. None — цитата не меняется или места нет."""
    if patch.op != "set" or not patch.quote or not (new := _text(patch.new)):
        return None
    for old in _text(patch.old):
        if (quote := _sub_once(patch.quote, old, new[0])) is not None:
            return quote
    return None


def _leaves(value: Any, prefix: str = "") -> dict[str, Any]:
    """Простые значения элемента списка по путям, без источника."""
    if isinstance(value, dict):
        items = ((k, v) for k, v in value.items() if k != "source")
    elif isinstance(value, list):
        items = ((str(i), v) for i, v in enumerate(value))
    else:
        return {prefix: value}
    out: dict[str, Any] = {}
    for key, item in items:
        out |= _leaves(item, f"{prefix}/{key}" if prefix else key)
    return out


def _mapping(old: Any, new: Any) -> dict[str, str] | None:
    """Запись значений элемента-образца → запись значений нового элемента; None — одно и то
    же значение образца становится разными значениями (место в строке не определить)."""
    before, after = _leaves(old), _leaves(new)
    mapping: dict[str, str] = {}
    for path, value in before.items():
        target = _text(after.get(path))
        new_text = target[0] if target else ""
        for text in _text(value):
            if mapping.setdefault(text, new_text) != new_text:
                return None
    return mapping


def _fill(text: str, mapping: dict[str, str], *, clear: bool) -> str | None:
    """Текст ячейки или абзаца образца со значениями нового элемента. Ячейка, в которой нет
    значений образца, при `clear` очищается: это данные образца, а не нового элемента."""
    stripped = text.strip()
    if stripped in mapping:
        return mapping[stripped]
    out, found = text, False
    for old in sorted(mapping, key=len, reverse=True):
        if old and _token(old, out):
            out = re.sub(rf"(?<![\w.-]){re.escape(old)}(?![\w-]|\.\d)", mapping[old], out)
            found = True
    if found:
        return out
    return "" if clear else None


def filled_quote(patch: Patch) -> str | None:
    """Строка текста документа (Markdown) для нового элемента: строка образца с его значениями."""
    if (
        patch.op != "append"
        or not patch.quote
        or (mapping := _mapping(patch.old, patch.new)) is None
    ):
        return None
    cells = _row_cells(patch.quote)
    if cells is None:
        return _fill(patch.quote, mapping, clear=False)
    raw = patch.quote.strip().strip("|").split("|")
    return "| " + " | ".join(_fill(c.strip(), mapping, clear=True) or "" for c in raw) + " |"


def _insert(place: _Row | Paragraph, patch: Patch, anchor) -> tuple[Any, str | None]:
    """Новый элемент — копия строки или абзаца образца после `anchor` (образец или прежний
    добавленный элемент). Возвращает вставленный элемент XML или причину внести вручную."""
    if isinstance(place, list):
        return None, "новый элемент добавляется вручную: образец — многострочный текст"
    mapping = _mapping(patch.old, patch.new)
    if mapping is None:
        return None, "значения строки-образца неоднозначны: добавьте элемент вручную"
    if isinstance(place, _Row):
        copy = deepcopy(place._tr)
        anchor.addnext(copy)
        for cell in _cells(_Row(copy, place._parent)):
            first, *rest = cell.paragraphs
            _set(first, _fill(cell.text, mapping, clear=True) or "")
            for paragraph in rest:
                _delete(paragraph._p)
        return copy, None
    text = _fill(place.text, mapping, clear=False)
    if text is None:
        return None, "в абзаце-образце нет значений элемента: добавьте элемент вручную"
    copy = deepcopy(place._p)
    anchor.addnext(copy)
    _set(Paragraph(copy, place._parent), text)
    return copy, None


_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_NUMBER = re.compile(r"^(?:раздел\s+)?\d+(?:\.\d+)*\.?\s*", re.IGNORECASE)
_NUMBERED = re.compile(r"^(?:раздел\s+)?(\d+(?:\.\d+)*)\.?\s", re.IGNORECASE)


def heading_key(text: str) -> str:
    """Заголовок для сравнения: без «#», номера раздела (его даёт автонумерация Word) и регистра."""
    return normalize(_NUMBER.sub("", text.strip().lstrip("#").strip()))


def _number(heading: str) -> tuple[int, ...] | None:
    """Номер раздела в заголовке: «3.2. Кадровое обеспечение» → (3, 2)."""
    m = _NUMBERED.match(heading.strip().lstrip("#").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def section_place(
    text: str, after: str | None, title: str | None = None
) -> tuple[int, int, str | None] | str:
    """Где вставить раздел в тексте документа (Markdown): номер строки (с 0) перед следующим
    разделом того же или более высокого уровня, уровень заголовка и заголовок раздела, после
    которого идёт новый. У нумерованного раздела («3.2. …») место — после предыдущего по
    номеру («3.1. …»), если он есть; иначе — после `after`. Если места нет — почему."""
    lines = text.split("\n")
    headings = [
        (i, len(m.group(1)), m.group(2))
        for i, line in enumerate(lines)
        if (m := _MD_HEADING.match(line))
    ]
    number = _number(title or "")
    if number and number[-1] > 1:
        previous = (*number[:-1], number[-1] - 1)
        siblings = [h for h in headings if _number(h[2]) == previous]
        if len(siblings) == 1:
            after = siblings[0][2]
    if not after:
        return len(lines), headings[-1][1] if headings else 2, None
    found = [h for h in headings if heading_key(h[2]) == heading_key(after)]
    if len(found) != 1:
        titles = "; ".join(f"«{h[2]}»" for h in headings) or "заголовков нет"
        many = "несколько разделов" if found else "нет раздела"
        return f"{many} «{after}» (разделы документа: {titles})"
    index, level, heading = found[0]
    following = [i for i, lvl, _ in headings if i > index and lvl <= level]
    return (following[0] if following else len(lines)), level, heading


def section_lines(title: str, body: str, level: int) -> list[str]:
    """Строки нового раздела в тексте документа: заголовок и абзацы через пустую строку."""
    out = ["#" * level + " " + title.strip(), ""]
    for paragraph in (line.strip() for line in body.splitlines() if line.strip()):
        out += [paragraph, ""]
    return out


def _is_heading(paragraph: Paragraph) -> bool:
    style = paragraph.style.name if paragraph.style is not None else ""
    return bool(re.match(r"^(?:heading|заголовок)\s*\d$", style, re.IGNORECASE))


def _headings(paragraphs: list[Paragraph], title: str) -> list[Paragraph]:
    """Абзацы с заголовком; если таких несколько (оглавление), — со стилем заголовка."""
    found = [p for p in paragraphs if heading_key(p.text) == heading_key(title)]
    return found if len(found) < 2 else [p for p in found if _is_heading(p)]


def _add_section(doc, patch: Patch) -> str | None:
    """Новый раздел перед следующим за `after` разделом (`patch.quote` — его заголовок) или в
    конце документа: заголовок — копия заголовка `after` (стиль и автонумерация), абзацы —
    копия первого абзаца текста раздела `after`."""
    body = [p for p in doc.paragraphs if p.text.strip()]
    after = _headings(body, patch.old) if patch.old else []
    if patch.old and len(after) != 1:
        return f"заголовок «{patch.old}» в документе {'не найден' if not after else 'не один'}"
    heading = after[0] if after else next((p for p in reversed(body) if _is_heading(p)), None)
    if heading is None:
        return "в документе не найдены заголовки разделов: добавьте раздел вручную"
    start = body.index(heading)
    text_style = next((p for p in body[start + 1 :] if not _is_heading(p)), None)
    if patch.quote:
        following = _headings(body[start + 1 :], patch.quote)
        if not following:
            return f"заголовок «{patch.quote}» в документе не найден: добавьте раздел вручную"
        anchor, before = following[0]._p, True
    else:
        anchor, before = doc.element.body[-1], True  # конец документа: перед sectPr
        if anchor.tag != qn("w:sectPr"):
            anchor, before = body[-1]._p, False
    new = {"title": "", "text": ""} | dict(patch.new or {})
    title = str(new["title"]).strip()
    if _number(title) and not _number(heading.text):  # номер даёт автонумерация Word
        title = _NUMBER.sub("", title)
    elements = [deepcopy(heading._p)]
    _set(Paragraph(elements[0], heading._parent), title)
    for line in (x.strip() for x in str(new["text"]).splitlines() if x.strip()):
        template = text_style._p if text_style is not None else heading._p
        element = deepcopy(template)
        paragraph = Paragraph(element, heading._parent)
        if text_style is None:
            paragraph.style = doc.styles["Normal"]
        _set(paragraph, line)
        elements.append(element)
    for element in elements:
        if before:
            anchor.addprevious(element)
        else:
            anchor.addnext(element)
            anchor = element
    return None


def patch_docx(content: bytes, patches: list[Patch]) -> PatchResult:
    doc = Document(io.BytesIO(content))
    applied, manual = [], []
    # места находятся по исходному тексту до правок: вторая правка той же строки таблицы
    # не теряет её из-за первой; добавления копируют образец до замен, удаления — последние
    order = {"append": 0, "remove": 2}
    places = [(p, _locate(doc, p)) for p in sorted(patches, key=lambda p: order.get(p.op, 1))]
    anchors: dict[int, Any] = {}  # образец → последний добавленный после него элемент
    not_added: set[str] = set()  # списки, где новый элемент не добавлен
    for patch, place in (pp for pp in places if pp[0].op != "remove"):
        element = None if isinstance(place, str) else _element(place)
        if patch.op == "add_section":
            reason = patch.reason or _add_section(doc, patch)
        elif patch.op == "append" and element is not None:
            inserted, reason = _insert(place, patch, anchors.get(id(element), element))
            if inserted is not None:
                anchors[id(element)] = inserted
        else:
            reason = place if isinstance(place, str) else _apply(place, patch)
        if patch.op == "append" and reason is not None:
            not_added.add(patch.label.rsplit("/", 1)[0])
        if reason is None:
            applied.append(patch.label)
        else:
            manual.append(f"{patch.label}: {reason}")
    # удаление элемента, замену которого добавить не удалось, не переносится; не удаляется и
    # место, где этот элемент остаётся, — вместе с другими удалениями этого места
    removals = [pp for pp in places if pp[0].op == "remove"]
    kept = {
        id(_element(place))
        for patch, place in removals
        if not isinstance(place, str) and patch.label.rsplit("/", 1)[0] in not_added
    }
    removed: set[int] = set()  # несколько удалений одной строки удаляют её один раз
    for patch, place in removals:
        element = None if isinstance(place, str) else _element(place)
        if element is not None and id(element) in kept:
            lost = patch.label.rsplit("/", 1)[0] in not_added
            manual.append(f"{patch.label}: {REPLACED if lost else _KEPT}")
            continue
        if element is not None and id(element) in removed:
            applied.append(patch.label)
            continue
        reason = place if isinstance(place, str) else _apply(place, patch)
        if reason is None and element is not None:
            removed.add(id(element))
        if reason is None:
            applied.append(patch.label)
        else:
            manual.append(f"{patch.label}: {reason}")
    # замена, место которой не найдено, уже видна в документе, если других правок хватило:
    # прежнего значения в тексте нет, новое есть (код компетенции в перечне результатов
    # обучения меняется вместе с кодом в таблице компетенций)
    text = "\n".join(p.text for p in _paragraphs(doc))
    shown = {
        p.label
        for p in patches
        if p.op == "set" and p.label not in applied and _shown(p.old, p.new, text)
    }
    applied += sorted(shown)
    manual = [m for m in manual if m.split(": ", 1)[0] not in shown]
    out = io.BytesIO()
    doc.save(out)
    return PatchResult(out.getvalue(), applied, manual)


def _values(value: Any) -> set[str]:
    items = value if isinstance(value, list) else [value]
    return {t for v in items for t in _text(v)}


def _shown(old: Any, new: Any, text: str) -> bool:
    """В тексте документа нет ни одного прежнего значения, которое правка убирает, и есть все
    новые, которые она добавляет."""
    gone, added = _values(old) - _values(new), _values(new) - _values(old)
    return (
        bool(gone)
        and not any(_token(v, text) for v in gone)
        and all(_token(v, text) for v in added)
    )
