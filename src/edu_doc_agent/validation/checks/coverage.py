"""Компетенции программы между документами: покрытие дисциплинами учебного плана, матрица
компетенций против плана, повторы кодов, несколько документов одного вида.

Коды сравниваются в канонической форме (`extraction/codes.py`): `ПКП-19-МО-1` в матрице и
`ПКП-МО-1` в плане — один код.
"""

import re
from collections import Counter

from edu_doc_agent.extraction.codes import canonical_code
from edu_doc_agent.extraction.curriculum import PlanEntry
from edu_doc_agent.extraction.llm_extract import normalize
from edu_doc_agent.validation.checks import (
    CheckOutcome,
    not_checked,
    passed,
    register,
    violation,
)
from edu_doc_agent.validation.units import ProgramDocuments, plan_entries_for

_KIND_TITLES = {
    "plan": "учебных плана",
    "characteristic": "общих характеристики",
    "ckmv": "ЦКМВ",
    "matrix": "матрицы компетенций",
}


def _codes(codes: list[str]) -> set[str]:
    return {canonical_code(c) for c in codes if c.strip()}


@register("competences_covered", fields=("entries", "competences", "final_attestation"))
def competences_covered(program: ProgramDocuments) -> CheckOutcome:
    """Каждую компетенцию программы (таблица 1.1 учебного плана) формирует хотя бы одна
    дисциплина, практика или ГИА учебного плана."""
    plan = program.plan
    if plan is None:
        return not_checked("нет учебного плана")
    if not plan.competences:
        return not_checked("не удалось прочитать перечень компетенций учебного плана (1.1)")
    if not plan.entries and not plan.final_attestation:
        return not_checked("не удалось прочитать строки учебного плана")
    common = [e for e in plan.entries if e.profile is None]
    profiles = list(dict.fromkeys(e.profile for e in plan.entries if e.profile is not None))
    gia = _codes([c for a in plan.final_attestation for c in a.competences])
    lines, sources = [], []
    for profile in profiles or [None]:
        entries = common + [e for e in plan.entries if profile is not None and e.profile == profile]
        formed = gia | _codes([c for e in entries for c in e.competences])
        missing = [c for c in plan.competences if canonical_code(c.code) not in formed]
        if missing:
            prefix = f"{profile}: " if profile is not None else ""
            lines.append(
                prefix
                + "не формируются ни одной строкой учебного плана: "
                + ", ".join(c.code for c in missing)
            )
            sources.extend(c.source for c in missing)
    if not lines:
        return passed()
    return violation("\n".join(lines), sources)


def _plan_rows(
    entries: list[PlanEntry], discipline: str, semester: int | None, profile: str | None
):
    name = normalize(discipline)
    if not name:
        return []
    return [
        e
        for e in entries
        if normalize(e.name).startswith(name)
        and (semester is None or e.semester == semester)
        # строка плана без профиля — общая для всех профилей
        and (
            profile in (None, "база")
            or e.profile is None
            or normalize(profile) in normalize(e.profile)
        )
    ]


_GIA = "государственная итоговая аттестация"


@register("matrix_matches_plan", fields=("entries", "competences", "final_attestation"))
def matrix_matches_plan(program: ProgramDocuments) -> CheckOutcome:
    """Компетенции дисциплины в матрице компетенций совпадают с её строками учебного плана
    (по названию, семестру и профилю), ГИА — с разделом 3 плана. Строки матрицы, которых нет
    в плане под тем же названием, сравнить нельзя: они перечисляются, а без расхождений
    правило не проверено, а не выполнено."""
    plan = program.plan
    if plan is None:
        return not_checked("нет учебного плана")
    if program.matrix is None:
        return not_checked("нет матрицы компетенций")
    if not program.matrix.rows:
        return not_checked("не удалось прочитать строки матрицы компетенций")
    if not plan.entries and not plan.final_attestation:
        return not_checked("не удалось прочитать строки учебного плана")
    lines: dict[str, None] = {}
    sources = []
    unmatched: dict[str, None] = {}
    for row in program.matrix.rows:
        if normalize(row.discipline).startswith(_GIA):
            in_plan = _codes([c for a in plan.final_attestation for c in a.competences])
        else:
            rows = _plan_rows(plan.entries, row.discipline, row.semester, row.profile)
            if not rows:
                unmatched[f"«{row.discipline}» (семестр {row.semester})"] = None
                continue
            in_plan = _codes([c for e in rows for c in e.competences])
        in_matrix = _codes(row.competences)
        if in_matrix == in_plan:
            continue
        parts = []
        if only_plan := sorted(in_plan - in_matrix):
            parts.append(f"только в плане: {', '.join(only_plan)}")
        if only_matrix := sorted(in_matrix - in_plan):
            parts.append(f"только в матрице: {', '.join(only_matrix)}")
        lines[f"«{row.discipline}» (семестр {row.semester}): {'; '.join(parts)}"] = None
        sources.append(row.source)
    skipped = ""
    if unmatched:
        total = len(program.matrix.rows)
        skipped = (
            f"не сверены строки матрицы, которых нет в учебном плане под тем же названием "
            f"({len(unmatched)} из {total}): {', '.join(unmatched)}"
        )
    if lines:
        found = "\n".join(f"- {line}" for line in lines)
        return violation(f"{found}\n{skipped}" if skipped else found, sources)
    return not_checked(skipped) if skipped else passed()


def _entry_title(entry: PlanEntry) -> str:
    details = []
    if entry.code:
        details.append(f"код {entry.code}")
    if entry.semester is not None:
        details.append(f"семестр {entry.semester}")
    if entry.profile:
        details.append(entry.profile)
    return f"«{entry.name}»" + (f" ({', '.join(details)})" if details else "")


@register("rpd_covers_plan", fields=("entries", "title", "discipline_code"))
def rpd_covers_plan(program: ProgramDocuments) -> CheckOutcome:
    """Для каждой дисциплины/практики плана загружена РПД/РПП. Повторные семестры одной
    дисциплины сопоставляются с одним документом; ГИА не требует РПД."""
    if program.plan is None:
        return not_checked("нет учебного плана")
    if not program.plan.entries:
        return not_checked("не удалось прочитать дисциплины и практики учебного плана")
    covered = {
        id(e) for course in program.courses for e in plan_entries_for(course.data, program.plan)
    }
    missing = [e for e in program.plan.entries if id(e) not in covered]
    if not missing:
        return passed()
    names = dict.fromkeys(_entry_title(e) for e in missing)
    documents: dict[tuple[str | None, str], str] = {}
    for entry in missing:
        key = (entry.code, "" if entry.code else normalize(entry.name))
        code = f" (код {entry.code})" if entry.code else ""
        documents.setdefault(key, f"«{entry.name}»{code}")
    return violation(
        "не загружены РПД/РПП для строк плана: " + "; ".join(names),
        [e.source for e in missing],
        missing_rpds=tuple(documents.values()),
    )


@register("matrix_covers_plan", fields=("entries", "final_attestation", "rows"))
def matrix_covers_plan(program: ProgramDocuments) -> CheckOutcome:
    """Обратная сверка: строки плана представлены в матрице с учётом семестра и профиля."""
    plan, matrix = program.plan, program.matrix
    if plan is None:
        return not_checked("нет учебного плана")
    if matrix is None:
        return not_checked("нет матрицы компетенций")
    if not matrix.rows:
        return not_checked("не удалось прочитать строки матрицы компетенций")
    if not plan.entries and not plan.final_attestation:
        return not_checked("не удалось прочитать строки учебного плана")
    covered = {
        id(e)
        for row in matrix.rows
        if not normalize(row.discipline).startswith(_GIA)
        for e in _plan_rows(plan.entries, row.discipline, row.semester, row.profile)
    }
    missing = [e for e in plan.entries if id(e) not in covered]
    names = _by_course(missing)
    sources = [e.source for e in missing]
    if plan.final_attestation and not any(
        normalize(row.discipline).startswith(_GIA) for row in matrix.rows
    ):
        names.append("государственная итоговая аттестация")
        sources.extend(a.source for a in plan.final_attestation)
    if not names:
        return passed()
    return violation("\n".join(f"- {name}" for name in names), sources)


_SEMESTER_SUFFIX = re.compile(r",?\s*тр\s*\d+\s*сем\.?$")


def _by_course(entries: list[PlanEntry]) -> list[str]:
    """Строки плана по дисциплинам: одна строка на дисциплину и профиль, семестры списком.
    Суффикс «тр N сем» в названии повторяет семестр и не разделяет дисциплины."""
    groups: dict[tuple[str | None, str, str | None], list[PlanEntry]] = {}
    for e in entries:
        name = _SEMESTER_SUFFIX.sub("", e.name).strip()
        groups.setdefault((e.code, normalize(name), e.profile), []).append(e)
    lines = []
    for (code, _, profile), group in groups.items():
        semesters = sorted({e.semester for e in group if e.semester is not None})
        details = [f"код {code}"] if code else []
        if len(semesters) == 1:
            details.append(f"семестр {semesters[0]}")
        elif semesters:
            details.append("семестры " + ", ".join(map(str, semesters)))
        if profile:
            details.append(profile)
        name = _SEMESTER_SUFFIX.sub("", group[0].name).strip()
        lines.append(f"«{name}»" + (f" ({', '.join(details)})" if details else ""))
    return lines


@register("no_duplicate_codes", fields=("competences",))
def no_duplicate_codes(program: ProgramDocuments) -> CheckOutcome:
    """В перечне компетенций учебного плана, характеристики, ЦКМВ и каждой РПД код не
    повторяется."""
    lists = {}
    if program.plan is not None:
        lists[program.plan.file] = [c.code for c in program.plan.competences]
    if program.characteristic is not None:
        lists[program.characteristic.file] = [c.code for c in program.characteristic.competences]
    if program.ckmv is not None:
        lists[program.ckmv.file] = [c.code for c in program.ckmv.competences]
    for course in program.courses:
        lists[course.filename] = [c.code for c in course.data.competences]
    if not any(lists.values()):
        return not_checked("не удалось прочитать перечни компетенций")
    lines = []
    for file, codes in lists.items():
        counts = Counter(canonical_code(c) for c in codes)
        if repeated := [code for code, n in counts.items() if n > 1]:
            lines.append(f"{file}: повторяются {', '.join(repeated)}")
    if not lines:
        return passed()
    return violation("\n".join(f"- {line}" for line in lines), [])


@register("single_document_per_kind")
def single_document_per_kind(program: ProgramDocuments) -> CheckOutcome:
    """Общая характеристика, ЦКМВ и матрица загружены по одному файлу: при нескольких
    проверяется только последний загруженный. Версии учебного плана (XLSX и отчёт DOCX)
    сверяются между собой правилом `plan_versions_match`."""
    lines = [
        f"загружено {len(files)} {_KIND_TITLES[kind]}: {', '.join(files)}; "
        f"проверяется последний — {files[-1]}"
        for kind, files in program.files_by_kind.items()
        if len(files) > 1 and kind != "plan"
    ]
    if not lines:
        return passed()
    return violation("\n".join(lines), [])
