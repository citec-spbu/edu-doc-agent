"""Применение подтверждённого изменения: правки в данные документов, перепроверка правилами
`method: code` и исправленный DOCX (правки в исходном файле) — в хранилище сессии."""

import asyncio
from dataclasses import replace
from pathlib import Path

from pydantic import BaseModel

from edu_doc_agent.dao.storage import FileStorageError
from edu_doc_agent.extraction.source import SourceRef
from edu_doc_agent.generation.document import Patch, patch_docx, patched_quote, source_for
from edu_doc_agent.orchestration.check import select_rules
from edu_doc_agent.orchestration.deps import GraphDeps
from edu_doc_agent.orchestration.edits import apply_edits
from edu_doc_agent.orchestration.program import invalidate, load_program
from edu_doc_agent.orchestration.state import OutputFile, empty_scope
from edu_doc_agent.orchestration.stores import Change, ChangeEdit, StoredDocument
from edu_doc_agent.validation.runner import check_with_code


async def save_corrected(
    deps: GraphDeps,
    session_id: str,
    change: Change,
    before: list[StoredDocument],
    after: list[StoredDocument],
) -> tuple[list[OutputFile], list[str]]:
    """Исправленные документы: правки изменения в исходном DOCX (`generation/document.py`),
    файл — в хранилище сессии. `before` — данные до правок (места значений в документе),
    `after` — после. Возвращает файлы и заметки: что внести в документ вручную."""
    if deps.storage is None:
        return [], []
    by_id = {d.document_id: d for d in before}
    changed = {d.document_id: d for d in after}
    files: list[OutputFile] = []
    notes: list[str] = []
    for n, doc_id in enumerate(dict.fromkeys(e.document_id for e in change.edits), start=1):
        document = by_id[doc_id]
        edits = [e for e in change.edits if e.document_id == doc_id]
        content = await _current_file(deps, document)
        if content is None or not document.filename.lower().endswith(".docx"):
            reason = "исходный файл не найден" if content is None else "файл не DOCX"
            notes.append(f"{document.filename}: {reason}, правки ({len(edits)}) внесите вручную")
            continue
        patches = _document_patches(document, edits)
        result = await asyncio.to_thread(patch_docx, content, patches)
        name = f"{Path(document.filename).stem} (исправлено).docx"
        key = await deps.storage.save(
            session_id=session_id,
            doc_id=f"corrected-{change.id}-{n}",  # свой ключ у каждого документа изменения
            filename=name,
            content=result.content,
        )
        corrected = _synced(changed[doc_id], patches, result.applied)
        await deps.stores.save_document(replace(corrected, file_key=key))
        files.append(
            {
                "storage_key": key,
                "filename": name,
                "kind": "corrected_document",
                "derived_from": document.filename,
                "derived_from_id": doc_id,
            }
        )
        note = f"{name}: перенесено правок {len(result.applied)} из {len(patches)}"
        if result.manual:
            note += f"; внесите вручную: {'; '.join(result.manual)}"
        notes.append(note)
    return files, notes


_SHARED = "место в документе общее с другими значениями: удалите вручную"
_REPLACED = "элемент заменён другим: удалите старый и добавьте новый вручную"


def _document_patches(document: StoredDocument, edits: list[ChangeEdit]) -> list[Patch]:
    """Правки для файла документа. Удаление переносится, только если документ не потеряет
    другое содержимое: в том же списке нет добавления (это замена элемента), и место (строка,
    абзац) не общее с элементами, которые остаются, в том числе с теми, чьё удаление само
    не переносится."""
    appended = {e.path for e in edits if e.op == "append"}
    places = _places(document.data)

    def quote(path: str) -> str | None:
        source = source_for(document.data, path)
        return source.quote if source else None

    removals = {e.path for e in edits if e.op == "remove"}
    reasons = {p: _REPLACED for p in removals if p.rsplit("/", 1)[0] in appended}
    while True:  # отказ от одного удаления может сделать место общим для других
        effective = removals - set(reasons)
        shared = {p for p in effective if (q := quote(p)) and set(places.get(q, [])) - effective}
        if not shared:
            break
        reasons |= dict.fromkeys(shared, _SHARED)
    patches = []
    for e in edits:
        if e.op == "remove" and e.path in reasons:
            patches.append(Patch(e.path, e.op, e.old, e.new, None, reasons[e.path]))
        else:
            patches += _patches(document, e)
    return patches


def _places(data: BaseModel) -> dict[str, list[str]]:
    """Цитата места в документе → пути элементов списков, которые там записаны."""
    places: dict[str, list[str]] = {}
    for name in type(data).model_fields:
        value = getattr(data, name)
        if not isinstance(value, list):
            continue
        for i, item in enumerate(value):
            source = getattr(item, "source", None)
            if isinstance(source, SourceRef) and source.quote:
                places.setdefault(source.quote, []).append(f"{name}/{i}")
    return places


def _patches(document: StoredDocument, edit: ChangeEdit) -> list[Patch]:
    """Правки для файла. Замена элемента списка целиком («competences/0» → {…}) — это правки
    изменившихся полей элемента: в документе меняется код, а не вся строка."""
    source = source_for(document.data, edit.path)
    quote = source.quote if source else None
    place = {"occurrence": _occurrence(document.text, source), "line": source and source.line}
    if edit.op == "set" and isinstance(edit.old, dict) and isinstance(edit.new, dict):
        return [
            Patch(f"{edit.path}/{key}", "set", edit.old.get(key), value, quote, **place)
            for key, value in edit.new.items()
            if key != "source" and edit.old.get(key) != value and not isinstance(value, dict | list)
        ]
    return [Patch(edit.path, edit.op, edit.old, edit.new, quote, **place)]


def _occurrence(text: str, source: SourceRef | None) -> tuple[int, int] | None:
    """Какая по счёту строка с цитатой источника в тексте документа и сколько таких строк."""
    if source is None or source.line is None or not source.quote:
        return None
    same = [i for i, line in enumerate(text.splitlines(), start=1) if line == source.quote]
    return (same.index(source.line), len(same)) if source.line in same else None


def _synced(document: StoredDocument, patches: list[Patch], applied: list[str]) -> StoredDocument:
    """Текст и цитаты источников как в исправленном файле: следующая правка ищет место
    значения по ним."""
    text = document.text
    for patch in (p for p in patches if p.label in applied):
        if patch.op == "set" and isinstance(patch.old, str) and "\n" in patch.old.strip():
            text = text.replace(patch.old, str(patch.new), 1)  # многострочный текст: блок
            continue
        if not patch.quote:
            continue
        new = "" if patch.op == "remove" else patched_quote(patch)
        if new is not None:  # удалённая строка остаётся пустой: номера строк не сдвигаются
            text = _replace_line(text, patch.quote, new, patch.line)
            _requote(document.data, patch.quote, new, patch.line)
    return replace(document, text=text)


def _replace_line(text: str, old: str, new: str, line: int | None) -> str:
    lines = text.split("\n")
    if line is not None and 0 < line <= len(lines) and lines[line - 1] == old:
        lines[line - 1] = new
        return "\n".join(lines)
    return text.replace(old, new, 1)


def _requote(value: object, old: str, new: str, line: int | None) -> None:
    """Цитата `old` в ссылках на источник с той же строкой текста → `new`: у одинаковой
    строки другого профиля цитата остаётся."""
    if isinstance(value, SourceRef):
        if value.quote == old and (line is None or value.line in (None, line)):
            value.quote = new
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            _requote(getattr(value, name), old, new, line)
    elif isinstance(value, dict):
        for item in value.values():
            _requote(item, old, new, line)
    elif isinstance(value, list | tuple):
        for item in value:
            _requote(item, old, new, line)


async def _current_file(deps: GraphDeps, document: StoredDocument) -> bytes | None:
    """Текущая версия файла: последний исправленный или исходный."""
    key = document.file_key or document.storage_key
    if not key or deps.storage is None:
        return None
    try:
        return await deps.storage.read(key)
    except FileStorageError:
        return None


async def apply_draft(
    deps: GraphDeps,
    session_id: str,
    run_id: str,
    change: Change,
    direction_code: str | None,
    finding_ids: list[str],
) -> tuple[list[str], list[OutputFile]]:
    """Правки черновика в данные и файлы документов, затронутые документы перепроверяются
    правилами `method: code`. Возвращает открытые замечания сессии и исправленные файлы."""
    before = await deps.stores.list_documents(session_id)
    after, errors = apply_edits(before, change.edits)
    if errors:
        await deps.stores.save_change(
            change.model_copy(update={"status": "failed", "problems": errors})
        )
        return finding_ids, []
    affected = {e.document_id for e in change.edits}
    changed = [d for d in after if d.document_id in affected]
    for d in changed:
        await deps.stores.save_document(d)
    invalidate(deps, session_id)
    program, _ = await load_program(deps, session_id)
    rules = select_rules(deps.rules_dir, direction_code, empty_scope())
    results = await asyncio.to_thread(
        check_with_code,
        rules,
        program,
        session_id=session_id,
        run_id=run_id,
        document_ids=affected,
    )
    # правила method: llm снимаются, только если на черновике они проверены и выполнены
    passed = results.passed_ids + change.verified_finding_ids
    await deps.stores.delete_findings(session_id, passed)
    await deps.stores.save_findings(session_id, results.findings)
    evaluated = set(passed) | {f.id for f in results.findings}
    open_ids = [i for i in finding_ids if i not in evaluated] + [f.id for f in results.findings]
    files, notes = await save_corrected(deps, session_id, change, before, changed)
    await deps.stores.save_change(
        change.model_copy(update={"status": "applied", "document_notes": notes})
    )
    return open_ids, files
