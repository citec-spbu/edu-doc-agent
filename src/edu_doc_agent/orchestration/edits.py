"""Правки данных документов: применение к данным извлечения и текст для пользователя."""

import copy
from dataclasses import replace
from typing import Any

from pydantic import ValidationError

from edu_doc_agent.generation.document import section_lines, section_place
from edu_doc_agent.orchestration.fields import field_title, path_title, value_text
from edu_doc_agent.orchestration.stores import Change, ChangeEdit, StoredDocument
from edu_doc_agent.validation.catalog import Rule
from edu_doc_agent.validation.checks import CHECK_FIELDS


def path_parts(path: str) -> list[str | int]:
    return [int(p) if p.isdigit() else p for p in path.strip("/").split("/") if p]


def get_value(data: Any, path: str) -> Any:
    for part in path_parts(path):
        data = data[part]
    return data


def set_value(data: Any, path: str, value: Any) -> None:
    parts = path_parts(path)
    if not parts:
        raise KeyError("пустой путь")
    for part in parts[:-1]:
        data = data[part]
    last = parts[-1]
    if isinstance(data, dict) and last not in data:
        raise KeyError(last)
    data[last] = value


def apply_edits(
    documents: list[StoredDocument], edits: list[ChangeEdit]
) -> tuple[list[StoredDocument], list[str]]:
    """Документы с правками и ошибки правок (неизвестный документ, путь, тип значения)."""
    by_id = {d.document_id: d for d in documents}
    dumps: dict[str, dict] = {}
    texts: dict[str, str] = {}
    errors = []
    for e in edits:
        document = by_id.get(e.document_id)
        if document is None:
            errors.append(f"нет документа {e.document_id}")
            continue
        dump = dumps.setdefault(e.document_id, document.data.model_dump(mode="json"))
        if e.op == "add_section":
            text = texts.get(e.document_id, document.text)
            error, texts[e.document_id] = add_section(text, e.new, dump)
            if error:
                errors.append(f"{document.filename}: {error}")
            continue
        try:
            if e.op == "set":
                set_value(
                    dump, e.path, _sources_kept(get_value(dump, e.path), copy.deepcopy(e.new))
                )
            elif e.op == "append":
                target = get_value(dump, e.path)
                if not isinstance(target, list):
                    raise TypeError(e.path)
                target.append(_with_source(copy.deepcopy(e.new), target, document.filename))
        except (KeyError, IndexError, TypeError):
            errors.append(f"{document.filename}: нет значения по пути «{e.path}»")
    # удаления после остальных правок, с конца списка: номера элементов — как в исходных данных
    removals = sorted(
        (e for e in edits if e.op == "remove" and e.document_id in dumps),
        key=lambda e: path_parts(e.path),
        reverse=True,
    )
    for e in removals:
        *parent, index = path_parts(e.path)
        try:
            container = get_value(dumps[e.document_id], "/".join(map(str, parent)))
            if not isinstance(container, list) or not isinstance(index, int):
                raise TypeError(e.path)
            del container[index]
        except (KeyError, IndexError, TypeError):
            errors.append(f"{by_id[e.document_id].filename}: нет элемента списка «{e.path}»")
    out = []
    for d in documents:
        if d.document_id in dumps:
            try:
                d = replace(
                    d,
                    data=type(d.data).model_validate(dumps[d.document_id]),
                    text=texts.get(d.document_id, d.text),
                )
            except ValidationError as error:
                errors.append(f"{d.filename}: {_type_error(error)}")
        out.append(d)
    return out, errors


def section_value(value: Any) -> dict[str, Any] | str:
    """Новый раздел из правки: заголовок, текст и раздел, после которого он идёт."""
    if not isinstance(value, dict):
        return "у нового раздела нужны title (заголовок) и text (текст)"
    title, text, after = value.get("title"), value.get("text"), value.get("after")
    if not isinstance(title, str) or not title.strip():
        return "у нового раздела нет заголовка (title)"
    if not isinstance(text, str) or not text.strip():
        return "у нового раздела нет текста (text)"
    if after is not None and not isinstance(after, str):
        return "after — заголовок раздела, после которого вставить новый"
    return {"title": title.strip(), "text": text.strip(), "after": after or None}


def add_section(text: str, value: Any, dump: dict) -> tuple[str | None, str]:
    """Текст документа с новым разделом (номера строк источников ниже сдвигаются) или
    причина, почему раздел не добавить, и прежний текст."""
    section = section_value(value)
    if isinstance(section, str):
        return section, text
    place = section_place(text, section["after"], section["title"])
    if isinstance(place, str):
        return place, text
    index, level, _ = place
    lines = text.split("\n")
    new = section_lines(section["title"], section["text"], level)
    if index > 0 and lines[index - 1].strip():
        new = ["", *new]
    _shift(dump, index + 1, len(new))
    return None, "\n".join([*lines[:index], *new, *lines[index:]])


def _shift(value: Any, start: int, by: int) -> None:
    """Номера строк (с 1) источников в данных документа с `start` — на `by` ниже."""
    if isinstance(value, dict):
        if isinstance(value.get("line"), int) and "file" in value and value["line"] >= start:
            value["line"] += by
        for item in value.values():
            _shift(item, start, by)
    elif isinstance(value, list):
        for item in value:
            _shift(item, start, by)


def _sources_kept(old: Any, new: Any) -> Any:
    """Новое значение с источниками прежнего: источник — место значения в документе из
    извлечения, правка его не задаёт (элементы списка — по номеру)."""
    if isinstance(old, dict) and isinstance(new, dict):
        if "source" in old:
            new["source"] = old["source"]
        for key, value in new.items():
            if key != "source" and key in old:
                new[key] = _sources_kept(old[key], value)
    elif isinstance(old, list) and isinstance(new, list):
        for i, value in enumerate(new):
            if i < len(old):
                new[i] = _sources_kept(old[i], value)
            elif isinstance(value, dict) and any(
                isinstance(o, dict) and "source" in o for o in old
            ):
                value["source"] = {"file": _file(old)}
    return new


def _file(items: list) -> str:
    return next(
        (
            i["source"].get("file", "")
            for i in items
            if isinstance(i, dict) and isinstance(i.get("source"), dict)
        ),
        "",
    )


def _with_source(item: Any, items: list, filename: str) -> Any:
    """Новый элемент списка, у элементов которого есть источник: источник — файл документа,
    место заполняется после переноса в файл (`corrected.py`)."""
    has_source = any(isinstance(i, dict) and "source" in i for i in items)
    if isinstance(item, dict) and has_source:
        item["source"] = {"file": filename}
    return item


def _type_error(error: ValidationError) -> str:
    """Первая ошибка типа: место по-русски и что не так, без отчёта pydantic целиком."""
    first = error.errors()[0]
    where = path_title("/".join(str(part) for part in first["loc"]))
    more = f" (и ещё ошибок: {error.error_count() - 1})" if error.error_count() > 1 else ""
    return f"значение «{where}» не подходит по типу: {first['msg']}{more}"


def top_field(path: str) -> str:
    return str(path_parts(path)[0])


def rules_using(rules: list[Rule], fields: set[str]) -> list[Rule]:
    def used(rule: Rule) -> set[str]:
        if rule.method == "llm":
            return set(rule.fields)
        return set(CHECK_FIELDS.get(rule.check or "", ()))

    return [r for r in rules if used(r) & fields]


def _fmt(value: Any, within: str = "") -> str:
    text = value_text(value, within)
    return text if len(text) <= 300 else text[:300] + "…"


def edit_text(e: ChangeEdit, titles: dict[str, str]) -> str:
    """Правка для пользователя: документ, место по-русски, было и стало."""
    document = titles.get(e.document_id, e.document_id)
    if e.op == "add_section":
        section = e.new if isinstance(e.new, dict) else {}
        place = f" после раздела «{section['after']}»" if section.get("after") else " в конце"
        return (
            f"{document}: добавить раздел «{section.get('title', '')}»{place}: "
            f"«{_fmt(section.get('text', ''))}»"
        )
    where = f"{document}, {path_title(e.path)}"
    within = next((p for p in reversed(e.path.split("/")) if not p.isdigit()), "")
    if e.op == "remove":
        return f"{where}: удалить «{_fmt(e.old, within)}»"
    if e.op == "append":
        return f"{where}: добавить «{_fmt(e.new, within)}»"
    if isinstance(e.old, dict) and isinstance(e.new, dict):  # элемент списка целиком
        changed = [
            f"{field_title(key, within)}: «{_fmt(e.old.get(key))}» → «{_fmt(value)}»"
            for key, value in e.new.items()
            if key != "source" and e.old.get(key) != value
        ]
        return f"{where}: {'; '.join(changed) or 'без изменений'}"
    return f"{where}: было «{_fmt(e.old)}», стало «{_fmt(e.new)}»"


def change_text(change: Change, titles: dict[str, str]) -> str:
    lines = ["Предлагаемое изменение:"]
    for i, e in enumerate(change.edits, start=1):
        lines.append(f"{i}. {edit_text(e, titles)}")
    if change.rationale:
        lines.append(f"Обоснование: {change.rationale}")
    if change.consequences:
        lines.append("Последствия:")
        lines += [f"- {c}" for c in change.consequences]
    return "\n".join(lines)
