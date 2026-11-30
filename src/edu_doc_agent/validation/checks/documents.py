"""Сверка РПД с учебным планом (`applies_to: documents`)."""

from edu_doc_agent.extraction.codes import canonical_code
from edu_doc_agent.extraction.curriculum import PlanEntry
from edu_doc_agent.extraction.llm_extract import normalize
from edu_doc_agent.extraction.models import WorkloadRow
from edu_doc_agent.validation.checks import (
    CheckOutcome,
    not_checked,
    passed,
    register,
    violation,
)
from edu_doc_agent.validation.units import CourseDocuments

_EPS = 0.01


def _fmt(value: float) -> str:
    return f"{value:g}"


def _entries(unit: CourseDocuments) -> tuple[PlanEntry, ...] | CheckOutcome:
    if unit.plan is None:
        return not_checked("нет учебного плана")
    if not unit.plan_entries:
        return not_checked("дисциплины нет в учебном плане (по коду и названию)")
    return unit.plan_entries


def _variants(entries: tuple[PlanEntry, ...]) -> dict[str, list[PlanEntry]]:
    """Строки плана по вариантам освоения: профиль и альтернативная траектория. Строки без
    профиля входят в каждый профиль, строки без траектории — в каждую траекторию профиля."""
    profiles = list(dict.fromkeys(e.profile for e in entries if e.profile is not None))
    variants: dict[str, list[PlanEntry]] = {}
    for profile in profiles or [None]:
        rows = [e for e in entries if e.profile in (None, profile)]
        trajectories = list(dict.fromkeys(e.trajectory for e in rows if e.trajectory is not None))
        for trajectory in trajectories or [None]:
            key = ", ".join(x for x in (profile, trajectory) if x)
            variants[key] = [e for e in rows if e.trajectory in (None, trajectory)]
    return variants


@register("credits_match_plan", fields=("credits",))
def credits_match_plan(unit: CourseDocuments) -> CheckOutcome:
    """З.е. дисциплины в РПД равны сумме з.е. по семестрам в учебном плане хотя бы для одного
    варианта освоения (профиля, траектории), если их несколько."""
    entries = _entries(unit)
    if isinstance(entries, CheckOutcome):
        return entries
    if unit.course.credits is None:
        return not_checked("не удалось прочитать трудоёмкость дисциплины в з.е.")
    variants = _variants(entries)
    if unknown := [e for rows in variants.values() for e in rows if e.credits is None]:
        semesters = ", ".join(str(e.semester) for e in unknown if e.semester is not None)
        where = f" (семестр {semesters})" if semesters else ""
        return not_checked(f"в учебном плане не прочитаны з.е. дисциплины{where}")
    sums = {profile: sum(e.credits or 0 for e in rows) for profile, rows in variants.items()}
    if any(abs(total - unit.course.credits) <= _EPS for total in sums.values()):
        return passed()
    in_plan = "; ".join(
        f"{profile}: {_fmt(total)} з.е." if profile else f"{_fmt(total)} з.е."
        for profile, total in sums.items()
    )
    return violation(
        f"в РПД {_fmt(unit.course.credits)} з.е., в учебном плане {in_plan}",
        [e.source for e in entries],
    )


@register("competences_match_plan", fields=("competences",))
def competences_match_plan(unit: CourseDocuments) -> CheckOutcome:
    """Компетенции дисциплины в РПД совпадают с компетенциями её строк в учебном плане.

    Если у дисциплины несколько вариантов освоения (профилей, траекторий), РПД сравнивается
    с ближайшим."""
    entries = _entries(unit)
    if isinstance(entries, CheckOutcome):
        return entries
    if not unit.course.competences:
        return not_checked("не удалось прочитать компетенции дисциплины")
    in_rpd = {canonical_code(c.code): c for c in unit.course.competences}
    candidates = []
    for profile, rows in _variants(entries).items():
        in_plan = {canonical_code(code) for e in rows for code in e.competences}
        if in_plan:
            only_rpd = sorted(set(in_rpd) - in_plan)
            only_plan = sorted(in_plan - set(in_rpd))
            candidates.append((len(only_rpd) + len(only_plan), profile, only_rpd, only_plan, rows))
    if not candidates:
        return not_checked("в учебном плане у дисциплины не указаны компетенции")
    _, profile, only_rpd, only_plan, rows = min(candidates, key=lambda c: c[0])
    if not only_rpd and not only_plan:
        return passed()
    parts = []
    if only_rpd:
        parts.append(f"только в РПД: {', '.join(only_rpd)}")
    if only_plan:
        where = f"в учебном плане ({profile})" if profile else "в учебном плане"
        parts.append(f"только {where}: {', '.join(only_plan)}")
    sources = [in_rpd[c].source for c in only_rpd] + [e.source for e in rows]
    return violation("; ".join(parts), sources)


def _hours(hours: dict[str, float]) -> dict[str, float]:
    return {normalize(k): v for k, v in hours.items() if v is not None}


def _hour_differences(row: WorkloadRow, entry: PlanEntry) -> list[str]:
    """Часы строки РПД, которые расходятся с той же строкой плана (по общим видам работы)."""
    out = []
    for in_rpd, in_plan in (
        (_hours(row.contact_hours), _hours(entry.contact_hours)),
        (_hours(row.self_study_hours), _hours(entry.self_study_hours)),
    ):
        for kind in sorted(set(in_rpd) & set(in_plan)):
            if abs(in_rpd[kind] - in_plan[kind]) > _EPS:
                out.append(f"{kind} {_fmt(in_rpd[kind])} ч, в плане {_fmt(in_plan[kind])} ч")
    return out


@register("workload_matches_plan", fields=("workload_table", "control_forms"))
def workload_matches_plan(unit: CourseDocuments) -> CheckOutcome:
    """Семестры таблицы трудоёмкости и форм контроля РПД есть у дисциплины в учебном плане, а
    часы по видам работы совпадают с часами плана того же семестра (хотя бы одной строки, если
    у семестра несколько вариантов освоения). Замечание ссылается на каждое место в РПД."""
    entries = _entries(unit)
    if isinstance(entries, CheckOutcome):
        return entries
    rows = [r for r in unit.course.workload_table if not r.is_total and r.semester is not None]
    forms = unit.course.control_forms
    if not rows and not forms:
        return not_checked("в РПД не прочитаны семестры таблицы трудоёмкости и форм контроля")
    by_semester: dict[int, list[PlanEntry]] = {}
    for e in entries:
        if e.semester is not None:
            by_semester.setdefault(e.semester, []).append(e)
    if not by_semester:
        return not_checked("в учебном плане не прочитаны семестры дисциплины")
    lines, sources = [], []
    extra = sorted(({r.semester for r in rows} | {f.semester for f in forms}) - set(by_semester))
    for semester in extra:
        places = [r.source for r in rows if r.semester == semester]
        places += [f.source for f in forms if f.semester == semester]
        in_plan = ", ".join(str(s) for s in sorted(by_semester))
        lines.append(
            f"в РПД семестр {semester} (мест: {len(places)}), в учебном плане у дисциплины "
            f"семестры {in_plan}"
        )
        sources += places
    for row in rows:
        plan_rows = by_semester.get(row.semester, [])
        if not plan_rows:
            continue
        variants = [_hour_differences(row, e) for e in plan_rows]
        if all(variants):
            closest = min(variants, key=len)
            lines.append(f"семестр {row.semester}: {'; '.join(closest)}")
            sources += [row.source, *(e.source for e in plan_rows)]
    if extra:
        sources += [e.source for e in entries]
    if not lines:
        return passed()
    return violation("\n".join(f"- {line}" for line in lines), sources)
