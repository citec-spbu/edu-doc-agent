"""Подграф «Проверка»: правила каталога из rules/, проверка кодом, агент-чекер и агент-ревьюер."""

import asyncio
import io
from datetime import datetime
from pathlib import Path

import pytest
from docx import Document
from graph_helpers import (
    RULES_DIR,
    Models,
    call,
    decision,
    entry,
    findings,
    inputs,
    make_graph,
    plan,
    row,
    rpd,
    run,
)

from edu_doc_agent.dao.storage import LocalFileStorage
from edu_doc_agent.orchestration import check as check_module
from edu_doc_agent.orchestration import make_input
from edu_doc_agent.orchestration.check import course_matches
from edu_doc_agent.orchestration.report import MAX_CHAT_FINDINGS, _unchecked_lines, check_report
from edu_doc_agent.orchestration.state import CheckSummary, empty_scope
from edu_doc_agent.reporting.protocol import (
    ProtocolHeader,
    protocol_docx,
    quote_text,
    unchecked_line,
    violation_title,
)
from edu_doc_agent.validation.findings import Finding
from edu_doc_agent.validation.runner import check_with_code
from edu_doc_agent.validation.units import CourseDoc, ProgramDocuments


def broken_rpd():
    return rpd(
        title="Физика",
        credits=6,
        competences=["УК-1", "УК-12", "ОПК-9"],
        workload_table=[row(1, 2, 36, 36), row(2, 2, 36, 36), row(None, 5, 72, 72)],
    )


def check(graph, run_id: str, files: list[str]) -> dict:
    state, _ = run(graph, make_input(run_id, "проверь", action="check", files=inputs(*files)))
    return state.values


def test_check_reports_violations_with_quote() -> None:
    graph, _ = make_graph(Models(), {"ok.md": ("rpd", rpd()), "bad.md": ("rpd", broken_rpd())})

    reply = check(graph, "r1", ["ok.md", "bad.md"])["reply"]

    assert "нарушений: 5" in reply
    assert "Итог: есть нарушения." in reply
    assert "итого (очная): 144 ч при 5 з.е., нужно 180 ч" in reply  # 1 з.е. = 36 ак. ч (СПбГУ)
    assert (
        "Ошибка. Физика: не выполнено правило "
        "«Универсальные компетенции дисциплины есть во ФГОС».\n"
    ) in reply
    assert "коды не из перечня: УК-12" in reply
    assert "коды не из перечня: ОПК-9" in reply
    assert (
        "Основание: fgos-02.03.02:3.2 (808 ред. от 08.02.2021): "
        "«Программа бакалавриата должна устанавливать следующие универсальные компетенции:»"
    ) in reply
    assert "итого (очная): 5 з.е., по семестрам 4 з.е." in reply
    assert "указано 6 з.е., в таблице (итого (очная)) 5 з.е." in reply
    assert "Математический анализ. Универсальные" not in reply
    assert (
        "Редакции нормативов: fgos-02.03.02: 808 ред. от 08.02.2021; "
        "spbu-os: 11144/1 от 24.08.2026."
    ) in reply


def test_recheck_replaces_findings() -> None:
    documents = {"bad.md": ("rpd", broken_rpd())}
    graph, deps = make_graph(Models(), documents)
    check(graph, "r1", ["bad.md"])

    # исправленная РПД: новая загрузка файла с тем же именем, ID документа тот же
    documents["v2/bad.md"] = ("rpd", rpd(title="Физика"))
    values = check(graph, "r2", ["bad.md", "v2/bad.md"])

    assert "нарушений: 0" in values["reply"]
    violations = [f for f in findings(deps, values["finding_ids"]) if f.status == "violation"]
    assert violations == []
    assert findings(deps, ["fgos-02.03.02-uk-codes:doc:bad.md"]) == []


def test_findings_are_not_duplicated_on_repeat() -> None:
    graph, _ = make_graph(Models(), {"bad.md": ("rpd", broken_rpd())})

    first = check(graph, "r1", ["bad.md"])["finding_ids"]
    second = check(graph, "r2", [])["finding_ids"]

    assert sorted(second) == sorted(first)
    assert len(set(second)) == len(second)


def test_documents_and_program_rules_with_plan() -> None:
    course = rpd(title="Физика", credits=4, discipline_code="001863", competences=["УК-1", "ОПК-2"])
    curriculum = plan(
        entry("Физика", "001863", 3, ["УК-1"], semester=3),
        entry("Учебная практика", "064682", 10, ["УК-1"], block="Блок.2..прки", semester=2),
        entry("Философия", "000001", 3, ["УК-5"]),
        gia=12,
    )
    graph, _ = make_graph(Models(), {"a.md": ("rpd", course), "plan.md": ("plan", curriculum)})

    reply = check(graph, "r1", ["a.md", "plan.md"])["reply"]

    assert "в РПД 4 з.е., в учебном плане 3 з.е." in reply
    assert "только в РПД: ОПК-2" in reply
    assert "ГИА 12 з.е., нужно 6–9 з.е." in reply
    assert "план: 10 з.е., нужно не менее 20" in reply
    assert "нет дисциплин: история, иностранный язык, безопасность жизнедеятельности" in reply


def test_documents_rule_without_plan_is_not_checked() -> None:
    graph, deps = make_graph(Models(), {"a.md": ("rpd", rpd())})

    values = check(graph, "r1", ["a.md"])

    unchecked = [f for f in findings(deps, values["finding_ids"]) if f.status == "not_checked"]
    # непроверенные правила одной причины — одной строкой
    line = next(
        x
        for x in _unchecked_lines(unchecked)
        if x.startswith("- Математический анализ: нет учебного плана")
    )
    assert "Трудоёмкость дисциплины совпадает в учебном плане и РПД" in line
    # в чате — первые строки, остальное в полном протоколе
    assert "…и ещё строк:" in values["reply"]


def test_scope_limits_courses_and_rule_sets() -> None:
    scope = {"courses": ["Физика"], "rule_sets": ["cross_check"]}
    models = Models(orchestrator=[decision(kind="check", scope=scope)])
    graph, _ = make_graph(models, {"ok.md": ("rpd", rpd()), "bad.md": ("rpd", broken_rpd())})

    state, _ = run(
        graph, make_input("r1", "сверь трудоёмкость физики", files=inputs("ok.md", "bad.md"))
    )

    reply = state.values["reply"]
    assert "нарушений: 2" in reply
    assert "ФГОС" not in reply.split("Каталог правил")[0]


# --- агент-чекер и агент-ревьюер -------------------------------------------------------------

GOALS = "Цель дисциплины — научить готовить борщ."
LLM_RULES = """\
- id: cross-check-goals
  title: Цели согласуются с результатами
  rule_set: cross_check
  applies_to: course
  doc_kinds: [discipline]
  method: llm
  criterion: Цели и результаты обучения об одной дисциплине.
  fields: [title, goals]
  severity: warning
  fixable: true
"""


@pytest.fixture
def llm_rules(tmp_path: Path) -> Path:
    (tmp_path / "cross_check.yaml").write_text(LLM_RULES, encoding="utf-8")
    return tmp_path


def answer(satisfied: bool, quote: str | None = None, explanation: str = "объяснение"):
    quotes = [{"document": "a.md", "quote": quote}] if quote else []
    return call("CheckerAnswer", satisfied=satisfied, explanation=explanation, quotes=quotes)


def run_checker(llm_rules: Path, models: Models):
    graph, deps = make_graph(models, {"a.md": ("rpd", rpd(goals=GOALS))}, rules_dir=llm_rules)
    values = check(graph, "r1", ["a.md"])
    return findings(deps, values["finding_ids"]), values["reply"]


def test_checker_satisfied(llm_rules: Path) -> None:
    models = Models(checker=[answer(True)])

    found, _ = run_checker(llm_rules, models)

    assert found == []
    assert models.calls("reviewer") == []


def test_checker_quote_fixed_then_reviewer_confirms(llm_rules: Path) -> None:
    models = Models(
        checker=[answer(False, "научить варить суп"), answer(False, "научить готовить борщ")],
        reviewer=[call("ReviewerVerdict", confirm=True, reason="цели о кулинарии")],
    )

    found, reply = run_checker(llm_rules, models)

    (f,) = [f for f in found if f.rule_id == "cross-check-goals"]
    assert f.status == "violation"
    assert f.method == "llm"
    assert f.evidence[0].quote == "научить готовить борщ"
    fix_request = models.calls("checker")[1][-1].content
    assert "цитаты «научить варить суп» нет в документе «a.md» дословно" in fix_request
    assert "Цитата (a.md): «научить готовить борщ»" in reply
    review = models.calls("reviewer")[0][-1].content
    assert "Данные документов (JSON)" in review and GOALS in review  # те же данные, что у чекера


def test_embedded_service_output_in_finding_and_summary_is_retried(llm_rules: Path) -> None:
    bad = "Есть замечание. <think>черновик</think>"
    quote = "научить готовить борщ"
    models = Models(
        checker=[answer(False, quote, bad), answer(False, quote, "Цели расходятся.")],
        reviewer=[call("ReviewerVerdict", confirm=True, reason="Подтверждено.")],
        reporter=[
            call("ReporterAnswer", message=bad),
            call("ReporterAnswer", message="Нужно уточнить цели."),
        ],
    )

    found, reply = run_checker(llm_rules, models)

    assert len(models.calls("checker")) == len(models.calls("reporter")) == 2
    assert any(f.message == "Цели расходятся." for f in found)
    assert reply.startswith("Нужно уточнить цели.\n\n")
    assert "черновик" not in reply


def test_checker_withdraws_after_review(llm_rules: Path) -> None:
    fake = [{"document": "a.md", "quote": "выдумка"}]
    models = Models(
        checker=[
            answer(False, "научить готовить борщ"),
            call("CheckerReply", keep=False, explanation="согласен"),
        ],
        reviewer=[call("ReviewerVerdict", confirm=False, reason="это пример", quotes=fake)],
    )

    found, _ = run_checker(llm_rules, models)

    assert [f for f in found if f.rule_id == "cross-check-goals"] == []
    # возражение ревьюера уходит чекеру; цитату, которой нет в документе, код помечает
    objection = models.calls("checker")[1][-1].content
    assert "Агент-ревьюер не согласен: это пример" in objection
    assert "[a.md] «выдумка» (нет в документе)" in objection


def test_disagreement_needs_human(llm_rules: Path) -> None:
    keep = [call("CheckerReply", keep=True, explanation="нарушение есть") for _ in range(3)]
    dispute = [call("ReviewerVerdict", confirm=False, reason="нарушения нет") for _ in range(3)]
    models = Models(checker=[answer(False, "научить готовить борщ"), *keep], reviewer=dispute)

    found, reply = run_checker(llm_rules, models)

    (f,) = [f for f in found if f.rule_id == "cross-check-goals"]
    assert f.needs_human
    assert f.opinions == ["Агент-чекер: нарушение есть", "Агент-ревьюер: нарушения нет"]
    assert "Требует проверки человеком." in reply
    assert "Чекер оставляет нарушение: нарушение есть" in models.calls("reviewer")[1][-1].content


def test_checker_gets_program_context(llm_rules: Path) -> None:
    course = rpd(title="Физика", goals=GOALS, discipline_code="001863")
    curriculum = plan(entry("Физика", "001863", 4, ["УК-1"], semester=3), gia=6)
    models = Models(checker=[answer(True)])
    graph, _ = make_graph(
        models, {"a.md": ("rpd", course), "plan.md": ("plan", curriculum)}, rules_dir=llm_rules
    )

    check(graph, "r1", ["a.md", "plan.md"])

    request = models.calls("checker")[0][1].content
    assert "Контекст программы:" in request
    assert "Учебный план: Физика, семестр 3, 4 з.е." in request
    assert "Компетенции, закреплённые за дисциплиной в учебном плане:\n- УК-1" in request


def test_unknown_plan_credits_do_not_block_llm_rules(llm_rules: Path) -> None:
    course = rpd(title="Физика", goals=GOALS, discipline_code="001863")
    curriculum = plan(entry("Физика", "001863", None, ["УК-1"], semester=3), gia=6)
    models = Models(checker=[answer(True)])
    graph, _ = make_graph(
        models, {"a.md": ("rpd", course), "plan.md": ("plan", curriculum)}, rules_dir=llm_rules
    )

    check(graph, "r1", ["a.md", "plan.md"])

    request = models.calls("checker")[0][1].content
    assert "Учебный план: Физика, семестр 3, з.е. не указаны" in request


def test_checker_without_valid_quotes_is_not_checked(llm_rules: Path) -> None:
    models = Models(checker=[answer(False, "выдумка") for _ in range(5)])

    found, _ = run_checker(llm_rules, models)

    (f,) = [f for f in found if f.rule_id == "cross-check-goals"]
    assert f.status == "not_checked"
    assert "за 4 исправления" in f.message


def test_quotes_of_satisfied_answer_are_not_verified(llm_rules: Path) -> None:
    models = Models(checker=[answer(True, "знает: выдумка")])

    found, _ = run_checker(llm_rules, models)

    assert found == []
    assert len(models.calls("checker")) == 1


def test_outcome_kind_label_is_removed_from_quote(llm_rules: Path) -> None:
    models = Models(
        checker=[answer(False, "знает: научить готовить борщ")],
        reviewer=[call("ReviewerVerdict", confirm=True, reason="цели о кулинарии")],
    )

    found, _ = run_checker(llm_rules, models)

    (f,) = [f for f in found if f.rule_id == "cross-check-goals"]
    assert f.evidence[0].quote == "научить готовить борщ"
    assert len(models.calls("checker")) == 1


def test_fix_request_suggests_similar_fragment(llm_rules: Path) -> None:
    models = Models(
        checker=[answer(False, "научить готовит борщ"), answer(False, "научить готовить борщ")],
        reviewer=[call("ReviewerVerdict", confirm=True, reason="цели о кулинарии")],
    )

    run_checker(llm_rules, models)

    fix_request = models.calls("checker")[1][-1].content
    assert "похожий фрагмент документа: «научить готовить борщ.»" in fix_request


def test_missing_field_is_not_checked_without_llm(llm_rules: Path) -> None:
    models = Models()
    graph, deps = make_graph(models, {"a.md": ("rpd", rpd(goals=None))}, rules_dir=llm_rules)

    values = check(graph, "r1", ["a.md"])

    (f,) = [f for f in findings(deps, values["finding_ids"]) if f.rule_id == "cross-check-goals"]
    assert f.status == "not_checked"
    assert f.message == "в документе не найдены: цели дисциплины"
    assert models.calls("checker") == []


def test_checker_can_report_insufficient_data(llm_rules: Path) -> None:
    reason = "Нельзя однозначно сопоставить ссылку на КИМ с текстом задания."
    models = Models(
        checker=[
            call("CheckerAnswer", satisfied=False, explanation=reason, not_checked_reason=reason)
        ]
    )

    found, _ = run_checker(llm_rules, models)

    (finding,) = [f for f in found if f.rule_id == "cross-check-goals"]
    assert finding.status == "not_checked"
    assert finding.message == reason
    assert models.calls("reviewer") == []


def test_assessment_rule_sends_tasks_and_outcomes_and_verifies_both_quotes() -> None:
    from edu_doc_agent.extraction.models import AssessmentLink, ControlMaterial, LearningOutcome
    from edu_doc_agent.extraction.source import SourceRef
    from edu_doc_agent.orchestration.checker import check_rule
    from edu_doc_agent.validation.catalog import load_rules
    from edu_doc_agent.validation.units import Unit

    source = SourceRef(file="rpd.md", line=1)
    outcome, task = "Вычисляет производные функций.", "Назовите столицу Франции."
    course = rpd(
        competences=["УК-1"],
        learning_outcomes=[LearningOutcome(competence_codes=["УК-1"], text=outcome, source=source)],
        assessments=[
            AssessmentLink(
                competence_code="УК-1", materials_raw="Вопросы к экзамену", source=source
            )
        ],
        control_materials=[
            ControlMaterial(
                kind="вопросы к экзамену", title="Вопросы к экзамену", items=[task], source=source
            )
        ],
    )
    rule = next(
        r
        for r in load_rules(Path(__file__).parents[3] / "rules")
        if r.id == "cross-check-assessments-vs-outcomes"
    )
    quotes = [{"document": "rpd.md", "quote": text} for text in (outcome, task)]
    models = Models(
        checker=[
            call(
                "CheckerAnswer", satisfied=False, explanation="Другая область знаний", quotes=quotes
            )
        ],
        reviewer=[call("ReviewerVerdict", confirm=True, reason="Задание не об анализе")],
    )
    unit = Unit("d1", course.title, course, ("rpd.md",))

    verdict = asyncio.run(
        check_rule(
            models("checker"), models("reviewer"), rule, unit, {"rpd.md": f"{outcome}\n{task}"}
        )
    )

    assert verdict.outcome.status == "violation"
    assert [e.quote for e in verdict.evidence] == [outcome, task]
    request = models.calls("checker")[0][1].content
    assert "control_materials" in request and task in request and outcome in request

    course.control_materials.clear()
    without_tasks = asyncio.run(check_rule(None, None, rule, unit, {}))
    assert without_tasks.outcome.status == "not_checked"
    assert "тексты оценочных материалов" in without_tasks.outcome.message


def test_assessment_coverage_finding_is_removed_after_corrected_upload(tmp_path: Path) -> None:
    import yaml

    from edu_doc_agent.extraction.models import AssessmentLink
    from edu_doc_agent.extraction.source import SourceRef
    from edu_doc_agent.validation.catalog import load_rules

    selected = {"cross-check-assessment-links", "cross-check-assessment-coverage"}
    rules = [
        r.model_dump(mode="json")
        for r in load_rules(Path(__file__).parents[3] / "rules")
        if r.id in selected
    ]
    (tmp_path / "cross_check.yaml").write_text(yaml.safe_dump(rules), encoding="utf-8")
    link = AssessmentLink(
        competence_code="УК-1", materials_raw="Тест", source=SourceRef(file="a.md", line=1)
    )
    course = rpd(assessments=[link])
    documents = {"a.md": ("rpd", course)}
    graph, deps = make_graph(Models(), documents, rules_dir=tmp_path)

    values = check(graph, "r1", ["a.md"])

    (finding,) = findings(deps, values["finding_ids"])
    assert finding.rule_id == "cross-check-assessment-coverage"
    assert finding.status == "violation"
    assert "ОПК-2" in finding.message
    fixed = course.model_copy(deep=True)
    fixed.assessments.append(link.model_copy(update={"competence_code": "ОПК-2"}))
    documents["v2/a.md"] = ("rpd", fixed)

    values = check(graph, "r2", ["v2/a.md"])

    assert findings(deps, values["finding_ids"]) == []
    assert findings(deps, [finding.id]) == []


def test_hanging_llm_rule_is_not_checked(llm_rules: Path, monkeypatch) -> None:
    async def hang(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(check_module, "LLM_RULE_TIMEOUT", 0.01)
    monkeypatch.setattr(check_module, "check_rule", hang)

    found, _ = run_checker(llm_rules, Models())

    (f,) = [f for f in found if f.rule_id == "cross-check-goals"]
    assert f.status == "not_checked"
    assert f.message.startswith("LLM не ответила за")


def test_ingested_files_are_skipped() -> None:
    graph, deps = make_graph(Models(), {"a.md": ("rpd", rpd())})
    check(graph, "r1", ["a.md"])

    _, nodes = run(graph, make_input("r2", "проверь", action="check", files=inputs("a.md")))

    assert "ingest" not in nodes
    assert deps.ingestor.paths == ["a.md"]


def test_course_names_match_by_word_stems() -> None:
    assert course_matches("Машинное обучение", "РПД по машинному обучению")
    assert course_matches("Математический анализ I", "матанализ") is False
    assert course_matches("Физика", "физика")


def test_rule_set_without_rules_is_reported(llm_rules: Path) -> None:
    scope = {"rule_sets": ["spbu"]}  # в каталоге llm_rules только cross_check
    graph, _ = make_graph(
        Models(orchestrator=[decision(kind="check", scope=scope)]),
        {"a.md": ("rpd", rpd())},
        rules_dir=llm_rules,
    )

    state, _ = run(graph, make_input("r1", "проверь по нормам СПбГУ", files=inputs("a.md")))

    reply = state.values["reply"]
    assert "Нет правил проверки для выбранных наборов (spbu)." in reply
    assert "Нет загруженных документов" not in reply


def test_unknown_course_is_reported() -> None:
    scope = {"missing_courses": ["Химия"]}  # дисциплина из запроса, которой нет в документах
    graph, _ = make_graph(
        Models(orchestrator=[decision(kind="check", scope=scope)]), {"a.md": ("rpd", rpd())}
    )

    state, _ = run(graph, make_input("r1", "проверь химию", files=inputs("a.md")))

    assert "Не найдены дисциплины: Химия." in state.values["reply"]


# --- протокол проверки файлом --------------------------------------------------------------


def test_protocol_file_is_saved_and_returned(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path)
    graph, _ = make_graph(
        Models(), {"ok.md": ("rpd", rpd()), "bad.md": ("rpd", broken_rpd())}, storage=storage
    )

    values = check(graph, "r1", ["ok.md", "bad.md"])

    (file,) = values["files"]
    assert file["kind"] == "check_protocol"
    assert (
        f"Полный протокол со всеми нарушениями и цитатами: «{file['filename']}»" in values["reply"]
    )
    text = [
        p.text
        for p in Document(io.BytesIO(asyncio.run(storage.read(file["storage_key"])))).paragraphs
    ]
    assert "Итог: есть нарушения. Без замечаний: 10, нарушений: 5, не проверено: 44." in text
    assert "Физика (ошибок: 5)" in text  # нарушения по документам
    assert "коды не из перечня: УК-12" in text


@pytest.mark.parametrize(
    "missing_count", [None, 0, 4, 5, 6, 8], ids=["no-plan", "0", "4", "5", "6", "8"]
)
def test_missing_documents_are_listed_in_chat_and_protocol(missing_count: int | None) -> None:
    names = [f"Дисциплина {i}" for i in range(1, (missing_count or 0) + 1)]
    if names:
        names[0] = "Учебная практика"
    entries = [entry(name, f"{i:06}", 4, ["УК-1"], semester=1) for i, name in enumerate(names, 1)]
    if entries:
        entries.append(entries[0].model_copy(update={"semester": 2}))
    program = ProgramDocuments(
        plan=plan(entry("Физика", "000000", 4, ["УК-1"]), *entries)
        if missing_count is not None
        else None,
        courses=(CourseDoc("d1", rpd(title="Физика"), "rpd.md"),),
        files_by_kind={"plan": ("plan.md",)} if missing_count is not None else {},
    )
    (rule,) = [
        rule
        for rule in check_module.select_rules(RULES_DIR, None, empty_scope())
        if rule.check == "rpd_covers_plan"
    ]
    found = check_with_code([rule], program, session_id="s1", run_id="r1").findings
    summary: CheckSummary = {
        "rules": 1,
        "rule_sets": ["cross_check"],
        "passed": int(not found),
        "finding_ids": [f.id for f in found],
        "missing": [],
        "direction_code": None,
        "unknown_courses": [],
        "missing_program_documents": check_module._missing_program_documents(program, []),
        "catalog_version": "v1",
        "editions": [],
    }
    reply = check_report(summary, found)

    program_docs = ["Общая характеристика образовательной программы", "ЦКМВ", "Матрица компетенций"]
    if missing_count is None:
        program_docs.insert(0, "Учебный план")
    rpds = [f"РПД/РПП «{name}» (код {i:06})" for i, name in enumerate(names, 1)]
    chat_items = program_docs + rpds[:5]
    if len(rpds) > 5:
        chat_items.append(f"и ещё {len(rpds) - 5} РПД/РПП")
    missing_section = reply.split("Недостающие документы:\n\n")[1].split("\n\n")[0]
    assert missing_section.splitlines() == [f"- {item}" for item in chat_items]
    assert "не загружены РПД/РПП для строк плана:" not in reply

    header = ProtocolHeader("Программа", "Итог", "", "v1", [], datetime(2026, 1, 1))
    content = protocol_docx(
        header, found, missing_program_documents=summary["missing_program_documents"]
    )
    paragraphs = Document(io.BytesIO(content)).paragraphs
    start = next(i for i, p in enumerate(paragraphs) if p.text == "Недостающие документы") + 1
    items = program_docs + rpds
    assert [(p.text, p.style.name) for p in paragraphs[start : start + len(items)]] == [
        (item, "List Bullet") for item in items
    ]
    assert all(p.style.name != "List Bullet" for p in paragraphs[start + len(items) :][:1])
    assert not any(p.text.startswith("не загружены РПД/РПП для строк плана:") for p in paragraphs)


def test_course_check_does_not_list_program_documents() -> None:
    assert check_module._missing_program_documents(ProgramDocuments(), ["Химия"]) == []


def test_chat_shows_most_important_findings_first() -> None:
    def finding(i: int, severity: str) -> Finding:
        return Finding(
            id=f"f{i}",
            session_id="s1",
            run_id="r1",
            rule_id=f"rule{i}",
            rule_title=f"Правило {i}",
            rule_set="cross_check",
            severity=severity,
            fixable=True,
            document_id="d1",
            course="Физика",
            status="violation",
            message="нарушено",
        )

    findings = [finding(i, "warning") for i in range(8)] + [
        finding(i, "error") for i in range(8, 16)
    ]
    summary = {
        "rules": 16,
        "rule_sets": [],
        "passed": 0,
        "finding_ids": [],
        "missing": [],
        "unknown_courses": [],
        "catalog_version": "v1",
        "editions": [],
    }

    reply = check_report(summary, findings, "Протокол.docx")

    # ошибки первыми
    assert "Самые важные нарушения:\n1. Ошибка. Физика: не выполнено правило «Правило 10»." in reply
    assert f"…и ещё нарушений: {len(findings) - MAX_CHAT_FINDINGS}." in reply
    assert "«Правило 7»" not in reply

    long = findings[8].model_copy(update={"message": "\n".join(f"- строка {i}" for i in range(9))})
    reply = check_report(summary, [long])
    assert "\n   - строка 4" in reply and "строка 5" not in reply  # детали — вложенным списком
    assert "…и ещё строк: 4 (в полном протоколе)" in reply

    rows = "; ".join(f"«Дисциплина {i}» (код {i:06d}, семестр 1)" for i in range(40))
    wide = findings[8].model_copy(update={"message": f"не загружены РПД для строк плана: {rows}"})
    reply = check_report(summary, [wide])
    assert "«Дисциплина 3»" in reply and "«Дисциплина 39»" not in reply
    assert "… (полностью в протоколе)" in reply


def test_document_rule_without_plan_is_not_checked() -> None:
    from edu_doc_agent.orchestration.checker import check_rule
    from edu_doc_agent.validation.catalog import load_rule_file
    from edu_doc_agent.validation.units import CourseDocuments, Unit

    (rule,) = [
        r
        for r in load_rule_file(Path(__file__).parents[3] / "rules" / "cross_check.yaml")
        if r.id == "cross-check-contradictions"
    ]
    unit = Unit("d1", "Физика", CourseDocuments(rpd(), None, (), ""), ("a.md",))

    verdict = asyncio.run(check_rule(None, None, rule, unit, {}))

    assert verdict.outcome.status == "not_checked"
    assert verdict.outcome.message == "нет учебного плана"


def test_checker_quotes_document_text_not_json() -> None:
    from graph_helpers import RULES_DIR

    from edu_doc_agent.extraction.source import SourceRef
    from edu_doc_agent.orchestration.checker import (
        CheckerAnswer,
        _texts_for,
        unit_fields,
        verify_answer,
    )
    from edu_doc_agent.validation.catalog import load_rule_file
    from edu_doc_agent.validation.units import CourseDoc, ProgramDocuments, units

    course = rpd(title="Физика", competences=["УК-1"])
    line = "| УК-1 | Способен осуществлять поиск |"
    course.competences[0].source = SourceRef(file="rpd.md", line=1, quote=line)
    program = ProgramDocuments(courses=(CourseDoc("d1", course, "rpd.md", line),))
    (rule,) = [r for r in load_rule_file(RULES_DIR / "cross_check.yaml") if r.method == "llm"][:1]
    rule = rule.model_copy(update={"fields": ["competences"]})
    (unit,) = units(rule.applies_to, rule.doc_kinds, program)
    fields = unit_fields(rule, unit)
    texts = _texts_for(unit, {"rpd.md": line}, fields)

    assert fields["rpd.md"]["competences"][0]["source"] == line  # строку документа можно цитировать

    def problems(quote: str) -> list[str]:
        quotes = [{"document": "rpd.md", "quote": quote}]
        return verify_answer(
            CheckerAnswer(satisfied=False, explanation="", quotes=quotes), unit, texts
        )

    assert problems("Способен осуществлять поиск") == []
    assert problems('"code": "УК-1"') != []  # запись данных — не цитата документа


def test_program_context_names_the_document_spelling_of_a_code() -> None:
    from edu_doc_agent.orchestration.checker import program_context
    from edu_doc_agent.validation.units import CourseDoc, ProgramDocuments, units

    course = rpd(title="Физика", discipline_code="001863", competences=["ПКП-УНК-03"])
    curriculum = plan(entry("Физика", "001863", 2, ["УНК-3"], semester=2))
    program = ProgramDocuments(courses=(CourseDoc("d1", course, "a.md", ""),), plan=curriculum)
    (unit,) = [u for u in units("course", ("discipline",), program)]

    assert "- УНК-3 (в РПД — ПКП-УНК-03):" in program_context(unit, program)


def test_violation_title_reads_as_broken_rule() -> None:
    """Название правила — требование: в перечне нарушений оно в кавычках после «не выполнено
    правило», без «Программа.» перед «В программе…» и без пометки «(ошибка)» после него."""
    f = Finding(
        id="f1",
        session_id="s1",
        run_id="r1",
        rule_id="fgos-uk-in-program",
        rule_title="В программе установлены все универсальные компетенции ФГОС",
        rule_set="fgos",
        severity="error",
        fixable=True,
        document_id=None,
        course=None,
        status="violation",
        message="характеристика: нет УК-9",
    )
    assert violation_title(f) == (
        "Ошибка. Не выполнено правило «В программе установлены все универсальные компетенции ФГОС»."
    )
    course = f.model_copy(
        update={
            "course": "Физика",
            "severity": "warning",
            "rule_title": "Объём Блока 2 «Практика» не менее 20 з.е.",
            "needs_human": True,
        }
    )
    assert violation_title(course) == (
        "Предупреждение. Физика: не выполнено правило «Объём Блока 2 „Практика“ не менее 20 з.е.». "
        "Требует проверки человеком."
    )
    assert violation_title(course, with_course=False).startswith("Предупреждение. Не выполнено")
    unchecked = f.model_copy(update={"status": "not_checked", "message": "нет учебного плана"})
    assert unchecked_line(unchecked) == (
        "Правило «В программе установлены все универсальные компетенции ФГОС» — нет учебного плана"
    )
    assert _unchecked_lines([unchecked]) == [f"- {unchecked_line(unchecked)}"]


def test_chat_details_are_nested_list_items() -> None:
    """Чат показывает ответ как Markdown: детали нарушения — вложенный список под пунктом,
    иначе строки склеиваются с заголовком в один абзац."""
    summary = {
        "rules": 12,
        "rule_sets": [],
        "passed": 0,
        "finding_ids": [],
        "missing": [],
        "unknown_courses": [],
        "catalog_version": "v1",
        "editions": [],
    }
    findings = [
        Finding(
            id=f"f{i}",
            session_id="s1",
            run_id="r1",
            rule_id=f"rule{i:02}",
            rule_title=f"Правило {i:02}",
            rule_set="cross_check",
            severity="error",
            fixable=False,
            document_id=None,
            course=None,
            status="violation",
            message=(
                "- «Физика»: часы 22, в «отчёт.docx» — 62\n\n- «Химия»: з.е. 3, в «отчёт.docx» — 4"
            ),
        )
        for i in range(1, 11)
    ]
    lines = check_report(summary, findings).splitlines()
    first = lines.index("1. Ошибка. Не выполнено правило «Правило 01».")
    assert lines[first + 1 : first + 3] == [
        "   - «Физика»: часы 22, в «отчёт.docx» — 62",
        "   - «Химия»: з.е. 3, в «отчёт.docx» — 4",
    ]
    tenth = lines.index("10. Ошибка. Не выполнено правило «Правило 10».")
    assert lines[tenth + 1].startswith("    - «Физика»")  # отступ под текст пункта «10. »


def test_report_after_fixes_shows_what_was_found_and_fixed() -> None:
    """Проверка с исправлением: итог — всё найденное проверкой, а не только оставшееся."""
    fixed = Finding(
        id="f1",
        session_id="s1",
        run_id="r1",
        rule_id="credits",
        rule_title="Трудоёмкость совпадает",
        rule_set="cross_check",
        severity="error",
        fixable=True,
        document_id="d1",
        course="Физика",
        status="violation",
        message="в РПД 8 з.е., в плане 6",
    )
    unchecked = fixed.model_copy(
        update={"id": "f2", "rule_title": "Оценочные материалы", "status": "not_checked"}
    )
    summary = {
        "rules": 12,
        "rule_sets": [],
        "passed": 10,
        "finding_ids": ["f1", "f2"],
        "missing": [],
        "unknown_courses": [],
        "catalog_version": "v1",
        "editions": [],
    }

    reply = check_report(summary, [unchecked], resolved=[fixed])

    assert reply.splitlines()[:2] == [
        "Проверка завершена. Без замечаний: 10, нарушений: 1, не проверено: 1. "
        "Исправлено: 1, осталось: 0.",
        "Итог: нарушения исправлены, проверка неполная.",
    ]
    assert "Исправлено:\n- Ошибка. Физика: не выполнено правило «Трудоёмкость совпадает»." in reply
    header = ProtocolHeader("Программа", "Итог", "", "v1", [], datetime(2026, 1, 1))
    content = protocol_docx(
        header, [unchecked], resolved=[fixed], fixes=["Физика, з.е.: было «8», стало «6»"]
    )
    texts = [p.text for p in Document(io.BytesIO(content)).paragraphs]
    start = texts.index("Исправлено в этом запуске")
    assert texts[start + 1 : start + 5] == [
        "Ошибка. Не выполнено правило «Трудоёмкость совпадает».",
        "в РПД 8 з.е., в плане 6",
        "Внесённые правки",
        "Физика, з.е.: было «8», стало «6»",
    ]


def test_table_row_quote_reads_as_text() -> None:
    row = "| УК-12 способен к поиску | умеет:<br>строить речь;<br/>владеет: | УК-1.1 Анализирует |"
    assert quote_text(row) == (
        "УК-12 способен к поиску; умеет: строить речь; владеет:; УК-1.1 Анализирует"
    )
    assert quote_text("слово " * 200).endswith(" …")


def test_summary_that_repeats_the_protocol_is_dropped() -> None:
    from graph_helpers import call

    from edu_doc_agent.llm import FakeChatModel
    from edu_doc_agent.orchestration.report import reporter_message

    protocol = "Изменение: внесено в данные.\n1. Физика, цели дисциплины: было «», стало «Цели.»"
    echo = FakeChatModel(messages=iter([call("ReporterAnswer", message=protocol)]))
    short = FakeChatModel(messages=iter([call("ReporterAnswer", message="Цели заменены.")]))

    assert asyncio.run(reporter_message(echo, protocol)) is None
    assert asyncio.run(reporter_message(short, protocol)) == "Цели заменены."


def test_review_progress_has_no_private_text(llm_rules: Path) -> None:
    from edu_doc_agent.orchestration.session import run_turn

    models = Models(
        checker=[answer(False, "научить готовить борщ")],
        reviewer=[call("ReviewerVerdict", confirm=True, reason="приватное рассуждение")],
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(goals=GOALS))}, rules_dir=llm_rules)
    events = []

    async def collect(event):
        events.append(event)

    turn = asyncio.run(
        run_turn(
            graph, "s1", "r", "проверь", files=inputs("a.md"), action="check", on_event=collect
        )
    )
    codes = [e.stage for e in events if e.type == "stage"]
    assert codes.index("check_llm") < codes.index("review") < codes.index("check_assemble")
    assert "приватное рассуждение" not in str(events)
    assert [e.delta for e in events if e.type == "token"] == [turn.reply]
