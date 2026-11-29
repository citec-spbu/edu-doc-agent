"""Версии учебного плана (выгрузка XLSX и отчёт DOCX) согласованы между собой.

Пакет программы содержит план в двух представлениях из одной системы планирования. Строки
сопоставляются по дисциплине (код, без кода — название), семестру, профилю и траектории;
сравниваются зачётные единицы, формы контроля, компетенции и часы.
"""

from collections import defaultdict

from edu_doc_agent.extraction.codes import canonical_code
from edu_doc_agent.extraction.curriculum import CurriculumPlan, PlanEntry
from edu_doc_agent.extraction.llm_extract import normalize
from edu_doc_agent.validation.checks import CheckOutcome, not_checked, passed, register, violation
from edu_doc_agent.validation.units import ProgramDocuments

_EPS = 1e-6


def _key(e: PlanEntry) -> tuple:
    who = e.code or normalize(e.name)
    return (who, e.semester, (e.profile or "").casefold(), (e.trajectory or "").casefold())


def _rows(plan: CurriculumPlan) -> dict[tuple, list[PlanEntry]]:
    rows: dict[tuple, list[PlanEntry]] = defaultdict(list)
    for e in plan.entries:
        rows[_key(e)].append(e)
    return rows


def _fmt(value: float) -> str:
    return f"{value:g}"


def _forms(e: PlanEntry) -> set[str]:
    return {normalize(c).replace("ё", "е") for c in e.control if c.strip()}


def _hours(e: PlanEntry) -> dict[str, float]:
    return {
        normalize(k): v
        for k, v in {**e.contact_hours, **e.self_study_hours}.items()
        if v is not None
    }


def _differences(a: PlanEntry, b: PlanEntry, other: str) -> list[str]:
    """Расхождения значений строки основной версии `a` и строки версии `other`."""
    out = []
    if a.credits is not None and b.credits is not None and abs(a.credits - b.credits) > _EPS:
        out.append(f"з.е. {_fmt(a.credits)}, в «{other}» — {_fmt(b.credits)}")
    if _forms(a) and _forms(b) and _forms(a) != _forms(b):
        out.append(f"контроль {', '.join(a.control)}, в «{other}» — {', '.join(b.control)}")
    ca, cb = {canonical_code(c) for c in a.competences}, {canonical_code(c) for c in b.competences}
    if ca and cb and ca != cb:
        only_a, only_b = sorted(ca - cb), sorted(cb - ca)
        parts = [
            f"только здесь: {', '.join(only_a)}" if only_a else "",
            f"только в «{other}»: {', '.join(only_b)}" if only_b else "",
        ]
        out.append("компетенции " + "; ".join(p for p in parts if p))
    if (
        a.active_hours is not None
        and b.active_hours is not None
        and abs(a.active_hours - b.active_hours) > _EPS
    ):
        out.append(
            f"часы активных и интерактивных форм {_fmt(a.active_hours)}, в «{other}» — "
            f"{_fmt(b.active_hours)}"
        )
    ha, hb = _hours(a), _hours(b)
    for kind in sorted(set(ha) & set(hb)):
        if abs(ha[kind] - hb[kind]) > _EPS:
            out.append(f"{kind} {_fmt(ha[kind])} ч, в «{other}» — {_fmt(hb[kind])} ч")
    return out


def _title(e: PlanEntry) -> str:
    details = [
        f"код {e.code}" if e.code else "",
        f"семестр {e.semester}" if e.semester else "",
        e.profile or "",
        e.trajectory or "",
    ]
    return f"«{e.name}» ({', '.join(d for d in details if d)})"


@register("plan_versions_match", fields=("entries",))
def plan_versions_match(program: ProgramDocuments) -> CheckOutcome:
    """Строки всех загруженных версий учебного плана совпадают со строками основной версии."""
    plan = program.plan
    others = [p for p in program.plans if p is not plan]
    if plan is None or not others:
        return passed()  # одна версия плана: сверять не с чем
    if not plan.entries:
        return not_checked("не удалось прочитать строки учебного плана")
    main = _rows(plan)
    lines, sources, unmatched = [], [], []
    for other in others:
        rows = _rows(other)
        for key, entries in main.items():
            pair = rows.get(key)
            if not pair:
                unmatched.append(f"{_title(entries[0])}: нет в «{other.file}»")
                continue
            for a, b in zip(entries, pair, strict=False):
                if diffs := _differences(a, b, other.file):
                    lines.append(f"{_title(a)}: {'; '.join(diffs)}")
                    sources += [a.source, b.source]
        unmatched += [
            f"{_title(e[0])}: нет в «{plan.file}»" for k, e in rows.items() if k not in main
        ]
    if lines:
        message = "\n".join(f"- {line}" for line in lines)
        if unmatched:
            message += f"\nНе сопоставлены строки: {len(unmatched)}"
        return violation(message, sources)
    if unmatched:
        return not_checked(
            f"не сопоставлены строки версий плана ({len(unmatched)}): " + "; ".join(unmatched[:10])
        )
    return passed()
