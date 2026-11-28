"""Связи и покрытие КИМ: корректные коды, пустые строки и неполные данные извлечения."""

from pathlib import Path

import pytest
from rpd_samples import SRC, rpd

from edu_doc_agent.extraction.models import AssessmentLink, Indicator, LearningOutcome
from edu_doc_agent.extraction.rpd import extract_rpd
from edu_doc_agent.validation.catalog import load_rules
from edu_doc_agent.validation.checks.assessments import assessment_coverage, assessment_links_valid
from edu_doc_agent.validation.runner import check_with_code
from edu_doc_agent.validation.units import CourseDoc, ProgramDocuments


def indicator(code="УК-1.1", owner="УК-1") -> Indicator:
    return Indicator(code=code, competence_code=owner, text="Применяет знания", source=SRC)


def assessment(competence=None, ind=None, materials="Тест", items=None) -> AssessmentLink:
    return AssessmentLink(
        competence_code=competence,
        indicator_code=ind,
        materials_raw=materials,
        materials=items or [],
        source=SRC,
    )


def test_valid_links_cover_competences_via_indicators_and_directly() -> None:
    course = rpd(
        indicators=[indicator()],
        assessments=[assessment(ind="УК-1.1"), assessment("ОПК-2")],
    )
    assert assessment_links_valid(course).status == "passed"
    assert assessment_coverage(course).status == "passed"


def test_canonical_codes_are_used_for_indicators_and_competences() -> None:
    course = rpd(
        competences=["ПКП-УНК-03"],
        indicators=[indicator("УНК-03.01", "ПКП-УНК-03")],
        assessments=[assessment("ПКП-УНК-3", "ПКП-12-УНК-3.1")],
    )
    assert assessment_links_valid(course).status == "passed"
    assert assessment_coverage(course).status == "passed"


@pytest.mark.parametrize(
    ("link", "message"),
    [
        (assessment("УК-9"), "компетенции УК-9 нет в перечне РПД"),
        (assessment(ind="УК-1.9"), "индикатора УК-1.9 нет в результатах обучения РПД"),
        (assessment("ОПК-2", "УК-1.1"), "не относится к компетенции ОПК-2"),
        (assessment(), "не указана компетенция или индикатор"),
    ],
)
def test_invalid_references_are_reported_with_source(link, message) -> None:
    course = rpd(indicators=[indicator()], assessments=[link])
    result = assessment_links_valid(course)
    assert result.status == "violation"
    assert message in result.message
    assert result.sources == (SRC,)
    assert assessment_coverage(course).status == "violation"


@pytest.mark.parametrize("materials", ["", "  ", "—", "-", "Нет", "не указано", "—; нет"])
def test_empty_and_placeholder_materials_do_not_provide_coverage(materials) -> None:
    course = rpd(competences=["УК-1"], assessments=[assessment("УК-1", materials=materials)])
    assert "не указаны оценочные средства" in assessment_links_valid(course).message
    assert assessment_coverage(course).message == "без оценочных средств компетенции: УК-1"


def test_materials_list_is_supported_without_raw_text() -> None:
    course = rpd(
        competences=["УК-1"],
        assessments=[assessment("УК-1", materials="", items=["—", "Тест"])],
    )
    assert assessment_links_valid(course).status == "passed"
    assert assessment_coverage(course).status == "passed"


def test_direct_competence_link_does_not_hide_uncovered_indicator() -> None:
    course = rpd(
        competences=["УК-1"],
        indicators=[indicator()],
        assessments=[assessment("УК-1")],
    )
    result = assessment_coverage(course)
    assert result.status == "violation"
    assert result.message == "без оценочных средств индикаторы: УК-1.1"
    assert SRC in result.sources


def test_outcome_codes_work_without_a_separate_indicator_column() -> None:
    course = rpd(
        competences=["УК-1"],
        learning_outcomes=[
            LearningOutcome(
                indicator_code="УК-1.1", competence_codes=["УК-1"], text="Считает", source=SRC
            )
        ],
        assessments=[assessment(ind="УК-1.1")],
    )
    assert assessment_links_valid(course).status == "passed"
    assert assessment_coverage(course).status == "passed"


def test_indicator_owner_can_be_recovered_only_by_exact_code_base() -> None:
    course = rpd(
        competences=["УК-1"],
        indicators=[indicator(owner=None)],
        assessments=[assessment(ind="УК-1.1")],
    )
    assert assessment_coverage(course).status == "passed"
    course.indicators[0].code = "ИУК-1.1"
    course.assessments[0].indicator_code = "ИУК-1.1"
    assert assessment_links_valid(course).status == "not_checked"
    assert assessment_coverage(course).status == "not_checked"


def test_indicator_owner_outside_rpd_is_a_violation() -> None:
    course = rpd(indicators=[indicator(owner="УК-9")], assessments=[assessment(ind="УК-1.1")])
    result = assessment_links_valid(course)
    assert result.status == "violation"
    assert "с компетенциями вне РПД: УК-9" in result.message
    assert assessment_coverage(course).status == "violation"


def test_conflicting_indicator_owners_do_not_cover_both_competences() -> None:
    course = rpd(
        indicators=[indicator(owner="УК-1"), indicator(owner="ОПК-2")],
        assessments=[assessment(ind="УК-1.1")],
    )
    result = assessment_links_valid(course)
    assert result.status == "violation"
    assert "связан с разными компетенциями: ОПК-2, УК-1" in result.message
    assert "без оценочных средств компетенции: ОПК-2, УК-1" in assessment_coverage(course).message


@pytest.mark.parametrize("check", [assessment_links_valid, assessment_coverage])
@pytest.mark.parametrize(
    "course",
    [rpd(competences=[]), rpd(), rpd(assessments=[assessment(ind="УК-1.1")])],
)
def test_missing_extracted_data_is_not_a_pass_or_an_invented_violation(check, course) -> None:
    assert check(course).status == "not_checked"


def test_known_violation_is_kept_when_other_links_cannot_be_checked() -> None:
    course = rpd(assessments=[assessment("УК-9"), assessment(ind="УК-1.1")])
    result = assessment_links_valid(course)
    assert result.status == "violation"
    assert "компетенции УК-9 нет" in result.message
    assert "Не проверено:" in result.message


def test_extracted_empty_kim_reaches_the_catalog_runner() -> None:
    text = """\
## 1.3 Результаты обучения
| Код и наименование компетенции | Планируемые результаты обучения | Код индикатора |
| --- | --- | --- |
| УК-1 Способен анализировать | знает: основы анализа | УК-1.1 Анализирует |

## 3.1.4 Оценочные средства
| № | Код индикатора | Контрольно-измерительные материалы (КИМ) |
| --- | --- | --- |
| 1 | УК-1.1 Анализирует | — |
"""
    course = extract_rpd(text, "rpd.md")
    rules = load_rules(Path(__file__).parents[3] / "rules")
    rules = [r for r in rules if r.check in {"assessment_links_valid", "assessment_coverage"}]
    program = ProgramDocuments(courses=(CourseDoc("d1", course, "rpd.md", text),))

    checked = check_with_code(rules, program, session_id="s1", run_id="r1")

    assert len(checked.findings) == 2
    assert all(f.status == "violation" and f.sources for f in checked.findings)
    assert all(not f.fixable for f in checked.findings)
