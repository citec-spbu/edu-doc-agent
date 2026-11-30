"""Связи компетенций и индикаторов РПД с оценочными средствами.

Проверяется структура извлечённых связей. При отсутствии таблиц результат — `not_checked`:
пустой список не позволяет отличить отсутствие данных в документе от ошибки извлечения.
Содержательное соответствие заданий результатам обучения проверяет отдельное LLM-правило.
"""

import re
from collections import defaultdict

from edu_doc_agent.extraction.codes import canonical_code
from edu_doc_agent.extraction.models import AssessmentLink, RPDExtraction
from edu_doc_agent.validation.checks import (
    CheckOutcome,
    not_checked,
    passed,
    register,
    violation,
)

_FIELDS = ("competences", "indicators", "learning_outcomes", "assessments")
_PLACEHOLDERS = {
    "нет",
    "отсутствует",
    "отсутствуют",
    "не указано",
    "не указаны",
    "не предусмотрено",
}


def _has_materials(link: AssessmentLink) -> bool:
    # materials_raw — резерв для источников, где список materials не был разбит извлекателем.
    values = link.materials if link.materials else re.split(r"[;\n]", link.materials_raw)
    return any(
        (text := value.strip(" \t\r\n.,;:—–-").casefold()) and text not in _PLACEHOLDERS
        for value in values
    )


def _indicators(course: RPDExtraction) -> dict[str, set[str]]:
    """Владельцы индикаторов из таблицы результатов; поддерживаются РПД без отдельного
    столбца индикаторов, где код индикатора указан у результата обучения."""
    owners: dict[str, set[str]] = defaultdict(set)
    for indicator in course.indicators:
        key = canonical_code(indicator.code)
        owners[key]  # индикатор известен даже без извлечённого владельца
        if indicator.competence_code:
            owners[key].add(canonical_code(indicator.competence_code))
    for outcome in course.learning_outcomes:
        if outcome.indicator_code:
            owners[canonical_code(outcome.indicator_code)].update(
                canonical_code(c) for c in outcome.competence_codes if c.strip()
            )
    # Только точное совпадение основы кода с известной компетенцией: УК-1.1 → УК-1.
    competences = {canonical_code(c.code) for c in course.competences}
    for key, codes in owners.items():
        base, separator, _ = key.rpartition(".")
        if not codes and separator and base in competences:
            codes.add(base)
    return dict(owners)


def _link_problems(
    link: AssessmentLink, competences: set[str], indicators: dict[str, set[str]]
) -> tuple[list[str], list[str]]:
    """Явные ошибки и недостающие данные для проверки одной ссылки."""
    problems, missing = [], []
    competence = canonical_code(link.competence_code or "")
    indicator = canonical_code(link.indicator_code or "")
    if not competence and not indicator:
        problems.append("не указана компетенция или индикатор")
    if competence and competence not in competences:
        problems.append(f"компетенции {link.competence_code} нет в перечне РПД")
    if indicator:
        if indicator not in indicators:
            if indicators:
                problems.append(f"индикатора {link.indicator_code} нет в результатах обучения РПД")
            else:
                missing.append("не удалось прочитать индикаторы результатов обучения РПД")
        else:
            owners = indicators[indicator]
            if not owners:
                missing.append(
                    f"не удалось определить компетенцию индикатора {link.indicator_code}"
                )
            elif unknown := sorted(owners - competences):
                problems.append(
                    f"индикатор {link.indicator_code} связан с компетенциями вне РПД: "
                    + ", ".join(unknown)
                )
            elif len(owners) > 1:
                problems.append(
                    f"индикатор {link.indicator_code} связан с разными компетенциями: "
                    + ", ".join(sorted(owners))
                )
            elif competence and competence not in owners:
                problems.append(
                    f"индикатор {link.indicator_code} не относится к компетенции "
                    f"{link.competence_code} (в результатах обучения: {', '.join(sorted(owners))})"
                )
    return problems, missing


@register("assessment_links_valid", fields=_FIELDS)
def assessment_links_valid(course: RPDExtraction) -> CheckOutcome:
    """Ссылки КИМ ведут к существующим компетенциям/индикаторам, материалы не пусты."""
    if not course.competences:
        return not_checked("не удалось прочитать перечень компетенций РПД")
    if not course.assessments:
        return not_checked(
            "не удалось прочитать связи компетенций и индикаторов с оценочными средствами"
        )
    competences = {canonical_code(c.code) for c in course.competences}
    indicators = _indicators(course)
    lines, sources, missing = [], [], []
    for number, link in enumerate(course.assessments, 1):
        problems, unavailable = _link_problems(link, competences, indicators)
        missing.extend(unavailable)
        if not _has_materials(link):
            problems.append("не указаны оценочные средства")
        if problems:
            target = link.indicator_code or link.competence_code or f"строка {number}"
            lines.append(f"{target}: {'; '.join(problems)}")
            sources.append(link.source)
    if lines:
        message = "\n".join(f"- {line}" for line in lines)
        if missing:
            message += "\nНе проверено: " + "; ".join(dict.fromkeys(missing))
        return violation(message, sources)
    return not_checked("; ".join(dict.fromkeys(missing))) if missing else passed()


@register("assessment_coverage", fields=_FIELDS)
def assessment_coverage(course: RPDExtraction) -> CheckOutcome:
    """Каждая компетенция и каждый извлечённый индикатор имеют непустые корректные КИМ.

    Строка для компетенции целиком покрывает компетенцию, но не подменяет явные связи
    отдельных индикаторов. Некорректные ссылки и пустые материалы в покрытие не входят.
    """
    if not course.competences:
        return not_checked("не удалось прочитать перечень компетенций РПД")
    if not course.assessments:
        return not_checked(
            "не удалось прочитать связи с оценочными средствами; покрытие не проверено"
        )
    competences = {canonical_code(c.code) for c in course.competences}
    indicators = _indicators(course)
    covered_competences, covered_indicators = set(), set()
    missing = []
    for link in course.assessments:
        problems, unavailable = _link_problems(link, competences, indicators)
        if not _has_materials(link) or problems:
            continue
        missing.extend(unavailable)
        if unavailable:
            continue
        if link.competence_code:
            covered_competences.add(canonical_code(link.competence_code))
        if link.indicator_code:
            key = canonical_code(link.indicator_code)
            covered_indicators.add(key)
            covered_competences.update(indicators[key])
    if missing:
        return not_checked("; ".join(dict.fromkeys(missing)) + "; покрытие не проверено")
    lines = []
    if uncovered := sorted(competences - covered_competences):
        lines.append("без оценочных средств компетенции: " + ", ".join(uncovered))
    if uncovered_indicators := sorted(set(indicators) - covered_indicators):
        lines.append("без оценочных средств индикаторы: " + ", ".join(uncovered_indicators))
    if not lines:
        return passed()
    sources = [c.source for c in course.competences if canonical_code(c.code) in uncovered]
    sources += [
        i.source for i in course.indicators if canonical_code(i.code) in uncovered_indicators
    ]
    sources += [
        o.source
        for o in course.learning_outcomes
        if o.indicator_code and canonical_code(o.indicator_code) in uncovered_indicators
    ]
    return violation("; ".join(lines), sources)
