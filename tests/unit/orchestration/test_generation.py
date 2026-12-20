"""Подграф «Генерация»: правки агента-генератора, проверка черновика кодом, подтверждение."""

import asyncio
import io

import pytest
from docx import Document
from graph_helpers import (
    RULES_DIR,
    Models,
    answer_id,
    ask,
    call,
    config,
    decision,
    entry,
    inputs,
    make_graph,
    plan,
    row,
    rpd,
    run,
)
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from edu_doc_agent.dao.storage import LocalFileStorage
from edu_doc_agent.extraction.models import AssessmentLink, Indicator, LearningOutcome
from edu_doc_agent.extraction.source import SourceRef
from edu_doc_agent.orchestration import make_input
from edu_doc_agent.orchestration.agent import answer_message
from edu_doc_agent.orchestration.check import select_rules
from edu_doc_agent.orchestration.corrected import _document_patches, _patches
from edu_doc_agent.orchestration.draft import new_places, review_draft, unsupported_edits
from edu_doc_agent.orchestration.edits import (
    apply_edits,
    edit_groups,
    edit_text,
    get_value,
    selected_groups,
)
from edu_doc_agent.orchestration.generation import (
    _change_edits,
    _checked_documents,
    fix_groups,
)
from edu_doc_agent.orchestration.state import empty_scope
from edu_doc_agent.orchestration.stores import ChangeEdit, StoredDocument
from edu_doc_agent.validation.catalog import load_rules
from edu_doc_agent.validation.findings import Finding

FID = "cross-check-rpd-credits-vs-workload-table:doc:a.md"
SRC_A = SourceRef(file="a.docx", line=1)


def propose(value, **kw):
    edit = {"course_id": "doc:a.md", "path": "credits", "value": value}
    return call("propose_change", edits=[edit], rationale="как в таблице", **kw)


def setup(*generator, orchestrator=None):
    """Сессия с проверенной РПД: 6 з.е. на титуле при 4 з.е. в таблице трудоёмкости."""
    models = Models(
        orchestrator=orchestrator or [decision(kind="change", scope={"finding_ids": [FID]})],
        generator=list(generator),
    )
    graph, deps = make_graph(models, {"a.md": ("rpd", rpd(title="Физика", credits=6))})
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))
    return graph, deps, models


def document(deps):
    return asyncio.run(deps.stores.get_document("s1", "doc:a.md"))


def changes(graph, deps):
    ids = asyncio.run(graph.aget_state(config())).values["change_ids"]
    return [asyncio.run(deps.stores.get_change("s1", i)) for i in ids]


def test_get_and_apply_edits() -> None:
    doc = StoredDocument("d1", "s1", "rpd", rpd(), "a.md")
    assert get_value(doc.data.model_dump(mode="json"), "workload_table/2/credits") == 4

    (changed,), errors = apply_edits(
        [doc], [ChangeEdit(document_id="d1", path="workload_table/2/credits", new=5)]
    )
    assert errors == []
    assert changed.data.workload_table[2].credits == 5

    _, errors = apply_edits([doc], [ChangeEdit(document_id="d1", path="credits", new="много")])
    assert errors[0].startswith("a.md: значение «трудоёмкость, з.е.» не подходит по типу: ")
    _, errors = apply_edits([doc], [ChangeEdit(document_id="d1", path="nope/1", new=1)])
    assert errors == ["a.md: нет значения по пути «nope/1»"]


def test_change_is_checked_confirmed_and_applied() -> None:
    graph, deps, models = setup(propose(7), propose(4, finding_ids=[FID]))

    paused, nodes = run(graph, make_input("r2", "исправь трудоёмкость физики"))

    assert nodes == ["start", "orchestrator", "generate", "confirm"]
    # первая правка не исправила замечание: код вернул её агенту
    rejected = models.calls("generator")[1][-1]
    assert isinstance(rejected, ToolMessage)
    assert f"замечание {FID} осталось" in rejected.content
    pending = paused.interrupts[0].value
    assert pending["type"] == "confirmation"
    assert pending["options"] == ["Применить", "Отклонить"]
    assert "Физика, трудоёмкость, з.е.: было «6», стало «4»" in pending["question"]
    assert (
        "будет снято замечание «Трудоёмкость дисциплины совпадает с итогом" in pending["question"]
    )

    done, nodes = run(graph, Command(resume="Применить"))

    assert nodes == ["ask_user", "apply_change", "reporter", "remember"]
    assert document(deps).data.credits == 4
    assert FID not in done.values["finding_ids"]
    assert "Изменение: внесено в данные." in done.values["reply"]


def test_rejected_change_keeps_data() -> None:
    graph, deps, _ = setup(propose(4))
    run(graph, make_input("r2", "исправь"))

    done, _ = run(graph, Command(resume="Отклонить"))

    assert document(deps).data.credits == 6
    assert FID in done.values["finding_ids"]
    assert "Изменение: отклонено пользователем." in done.values["reply"]


def test_free_text_at_confirmation_goes_to_the_generator() -> None:
    graph, deps, models = setup(propose(4), propose(4))
    run(graph, make_input("r2", "исправь"))

    again, nodes = run(graph, Command(resume="добавь обоснование со ссылкой на таблицу"))

    assert nodes == ["ask_user", "apply_change", "generate", "confirm"]
    # тот же генератор продолжает работу: прежний черновик и ответ пользователя — в ней
    work = models.calls("generator")[1]
    assert any(getattr(m, "tool_calls", None) for m in work)
    # ответ — вместе с черновиком, как его видит пользователь: номера правок те же
    note = work[-1].content
    assert note.startswith("Черновик, который видит пользователь:\nПредлагаемое изменение:\n1. ")
    assert note.endswith(
        "Ответ пользователя на черновик (не кнопка): добавь обоснование со ссылкой на таблицу"
    )
    assert again.interrupts[0].value["type"] == "confirmation"
    statuses = sorted(c.status for c in changes(graph, deps))
    assert statuses == ["draft", "superseded"]


def test_question_at_confirmation_is_explained_and_asked_again() -> None:
    explain = call("explain_draft", answer="В таблице трудоёмкости итог — 4 з.е.")
    graph, deps, models = setup(propose(4, finding_ids=[FID]), explain)
    run(graph, make_input("r2", "исправь"))

    again, nodes = run(graph, Command(resume="объясни расчёт"))

    assert nodes == ["ask_user", "apply_change", "generate", "confirm"]
    pending = again.interrupts[0].value
    assert pending["type"] == "confirmation"
    assert pending["question"].startswith("В таблице трудоёмкости итог — 4 з.е.\n\n")
    assert "Физика, трудоёмкость, з.е.: было «6», стало «4»" in pending["question"]
    assert [c.status for c in changes(graph, deps)] == ["draft"]  # черновик тот же
    run(graph, Command(resume="Применить"))
    assert document(deps).data.credits == 4


def test_refusal_in_text_rejects_the_draft() -> None:
    graph, deps, _ = setup(propose(4), call("reject_draft", reason="пользователь против"))
    run(graph, make_input("r2", "исправь"))

    done, nodes = run(graph, Command(resume="не надо, пусть останется 6"))

    assert nodes == ["ask_user", "apply_change", "generate", "reporter", "remember"]
    assert document(deps).data.credits == 6
    assert "Изменение: отклонено пользователем." in done.values["reply"]


def test_generator_asks_user_for_missing_data() -> None:
    graph, _, models = setup(ask("Какая трудоёмкость верная?", ["4", "6"]), propose(4))

    paused, _ = run(graph, make_input("r2", "исправь"))

    assert paused.interrupts[0].value == {
        "type": "missing_data",
        "question": "Какая трудоёмкость верная?",
        "options": ["4", "6"],
        "change_id": None,
    }
    confirm, nodes = run(graph, Command(resume="4"))

    assert nodes == ["ask_user", "generate", "confirm"]
    assert models.calls("generator")[1][-1].content.endswith("выбран вариант): 4")
    assert confirm.interrupts[0].value["type"] == "confirmation"


def test_check_and_fix_targets_fixable_findings() -> None:
    models = Models(orchestrator=[decision(kind="check_and_fix")], generator=[propose(4)])
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(title="Физика", credits=6))})

    paused, nodes = run(graph, make_input("r1", "проверь и исправь", files=inputs("a.md")))

    assert nodes[-3:] == ["check", "generate", "confirm"]
    goal = models.calls("generator")[0][-1].content
    assert f"- {FID}: Трудоёмкость дисциплины совпадает с итогом" in goal


def test_remove_and_append_list_items() -> None:
    doc = StoredDocument("d1", "s1", "rpd", rpd(competences=["УК-1", "УК-2", "УК-3"]), "a.md")
    edits = [
        ChangeEdit(document_id="d1", path="competences/0", op="remove"),
        ChangeEdit(document_id="d1", path="competences/2", op="remove"),
        ChangeEdit(
            document_id="d1",
            path="competences",
            op="append",
            new={"code": "ОПК-1", "source": {"file": "a.md"}},
        ),
    ]

    (changed,), errors = apply_edits([doc], edits)

    assert errors == []
    assert [c.code for c in changed.data.competences] == ["УК-2", "ОПК-1"]
    _, errors = apply_edits(
        [doc], [ChangeEdit(document_id="d1", path="competences/7", op="remove")]
    )
    assert errors == ["a.md: нет элемента списка «competences/7»"]


@pytest.mark.parametrize("bad_path", ["credit", "workload_table/9/credits"])
def test_wrong_path_returned_to_generator(bad_path: str) -> None:
    wrong = call(
        "propose_change",
        edits=[{"course_id": "doc:a.md", "path": bad_path, "value": 4}],
        rationale="",
    )
    graph, _, models = setup(wrong, propose(4))

    run(graph, make_input("r2", "исправь"))

    assert f"нет значения по пути «{bad_path}»" in models.calls("generator")[1][-1].content


def test_whole_workload_table_edit_is_reviewed() -> None:
    """Правка всей таблицы трудоёмкости, а не одной строки, проверяется без сбоя."""
    _, deps, _ = setup()
    documents = asyncio.run(deps.stores.list_documents("s1"))
    table = documents[0].data.model_dump(mode="json")["workload_table"]
    edit = ChangeEdit(document_id="doc:a.md", path="workload_table", new=table)
    rules = select_rules(deps.rules_dir, "02.03.02", empty_scope())

    review = asyncio.run(review_draft(deps, "s1", "r2", rules, documents, [edit], []))

    assert review.problems == []
    assert not any("всего часов" in c for c in review.consequences)


# --- проверка с исправлением по документам и исправленный файл ------------------------------


def fix_two_documents(*answers: str):
    edit = lambda doc: {"course_id": doc, "path": "credits", "value": 4}  # noqa: E731
    models = Models(
        orchestrator=[decision(kind="check_and_fix")],
        generator=[
            call("propose_change", edits=[edit("doc:a.md")], rationale="как в таблице"),
            call("propose_change", edits=[edit("doc:b.md")], rationale="как в таблице"),
        ],
    )
    documents = {
        "a.md": ("rpd", rpd(title="Физика", credits=6)),
        "b.md": ("rpd", rpd(title="Химия", credits=6)),
    }
    graph, deps = make_graph(models, documents)
    state, _ = run(graph, make_input("r1", "проверь и исправь", files=inputs("a.md", "b.md")))
    steps = [state]
    for answer in answers:
        state, _ = run(graph, Command(resume=answer))
        steps.append(state)
    return steps, models


def test_check_and_fix_confirms_each_document() -> None:
    (first, second, done), models = fix_two_documents("Применить", "Отклонить")

    # одно изменение на документ: сначала «Физика», потом «Химия»
    pending = first.interrupts[0].value
    assert "Физика, трудоёмкость, з.е.: было «6», стало «4»" in pending["question"]
    assert "После этого документа к исправлению ещё: 1." in pending["question"]
    assert pending["options"] == ["Применить", "Отклонить", "Завершить исправления"]
    pending = second.interrupts[0].value
    assert "Химия, трудоёмкость, з.е.:" in pending["question"]
    assert pending["options"] == ["Применить", "Отклонить"]  # документов больше нет
    reply = done.values["reply"]
    assert "Изменение: внесено в данные." in reply
    assert "Изменение: отклонено пользователем." in reply
    # найденное проверкой: исправленное «Физика» и оставшееся «Химия»
    assert "нарушений: 2, не проверено: 44. Исправлено: 1, осталось: 1." in reply
    assert "Итог: есть нарушения." in reply
    assert "Исправлено:\n- Ошибка. Физика: не выполнено правило «Трудоёмкость" in reply
    assert "Не исправлено:\n1. Ошибка. Химия:" in reply
    assert "снято замечание" not in reply  # снятое — в «Исправлено» отчёта проверки
    goal = models.calls("generator")[1][-1].content
    assert "Химия" in goal and "Физика" not in goal  # цель — замечания одного документа
    # следующий документ генератор начинает с чистой работы, а не с работы над прежним
    assert not any(getattr(m, "tool_calls", None) for m in models.calls("generator")[1])


def test_stop_finishes_check_and_fix() -> None:
    (_, done), models = fix_two_documents("Завершить исправления")

    assert done.next == ()
    assert len(models.calls("generator")) == 1  # «Химию» не исправляли
    assert "Изменение: отклонено пользователем." in done.values["reply"]


def test_stop_answers_a_generator_question_in_check_and_fix() -> None:
    models = Models(
        orchestrator=[decision(kind="check_and_fix")],
        generator=[call("ask_user", question="Сколько з.е. верно?", options=["4", "6"])],
    )
    documents = {
        "a.md": ("rpd", rpd(title="Физика", credits=6)),
        "b.md": ("rpd", rpd(title="Химия", credits=6)),
    }
    graph, _ = make_graph(models, documents)
    asked, _ = run(graph, make_input("r1", "найди ошибки и поправь", files=inputs("a.md", "b.md")))

    done, _ = run(graph, Command(resume="Завершить исправления"))

    assert asked.interrupts[0].value["options"] == ["4", "6", "Завершить исправления"]
    assert done.next == ()
    assert len(models.calls("generator")) == 1  # «Химию» не исправляли
    assert done.values["fix_queue"] == []


def test_applied_change_produces_corrected_document(tmp_path) -> None:
    path = tmp_path / "a.docx"
    original = Document()
    original.add_paragraph("Трудоемкость в зачетных единицах: 6")
    original.save(path)
    title = SourceRef(file="a.docx", line=1, quote="Трудоемкость в зачетных единицах: 6")
    course = rpd(title="Физика", credits=6, sources={"credits": title})
    fid = "cross-check-rpd-credits-vs-workload-table:doc:a.docx"
    edit = {"course_id": "doc:a.docx", "path": "credits", "value": 4}
    models = Models(
        orchestrator=[decision(kind="change", scope={"finding_ids": [fid]})],
        generator=[call("propose_change", edits=[edit], rationale="как в таблице")],
    )
    storage = LocalFileStorage(tmp_path / "storage")
    key = asyncio.run(
        storage.save(session_id="s1", doc_id="a", filename="a.docx", content=path.read_bytes())
    )
    file = {"document_id": "doc:a.docx", "storage_key": key, "filename": "a.docx"}
    graph, _ = make_graph(models, {key: ("rpd", course)}, storage=storage)
    run(graph, make_input("r1", "проверь", action="check", files=[file]))
    run(graph, make_input("r2", "исправь трудоёмкость"))

    done, _ = run(graph, Command(resume="Применить"))

    (corrected,) = done.values["files"]
    assert corrected["kind"] == "corrected_document"
    assert corrected["filename"] == "a (исправлено).docx"
    assert corrected["derived_from"] == "a.docx"
    assert corrected["derived_from_id"] == "doc:a.docx"
    content = asyncio.run(storage.read(corrected["storage_key"]))
    assert Document(io.BytesIO(content)).paragraphs[0].text == "Трудоемкость в зачетных единицах: 4"
    assert "Документ: a (исправлено).docx: перенесено правок 1 из 1" in done.values["reply"]


def test_whole_item_edit_shows_and_transfers_changed_fields() -> None:
    old = {"code": "УК-12", "name": "способен", "source": {"file": "a.docx"}}
    edit = ChangeEdit(document_id="d1", path="competences/0", old=old, new={**old, "code": "УК-1"})

    assert edit_text(edit, {"d1": "Физика"}) == "Физика, компетенции, №1: код: «УК-12» → «УК-1»"
    src = SourceRef(file="a.docx", line=1, quote="| УК-12 способен")
    course = rpd(competences=["УК-12"])
    course.competences[0].source = src
    doc = StoredDocument("d1", "s1", "rpd", course, "a.docx")
    (patch,) = _patches(doc, edit)
    assert (patch.label, patch.old, patch.new, patch.quote) == (
        "competences/0/code",
        "УК-12",
        "УК-1",
        "| УК-12 способен",
    )


def test_renamed_competence_code_follows_into_its_references() -> None:
    """Код компетенции — одна сущность: правка кода в перечне переносит его в индикаторы,
    связи с оценочными средствами и результаты обучения того же документа."""
    from edu_doc_agent.orchestration.generation import Edit

    src = SourceRef(file="a.docx", line=1)
    course = rpd(competences=["УК-12", "ОПК-1"])
    course.indicators = [
        Indicator(code="УК-1.1", competence_code="УК-12", text="ищет", source=src),
        Indicator(code="ОПК-1.1", competence_code="ОПК-1", text="решает", source=src),
    ]
    course.assessments = [
        AssessmentLink(competence_code="УК-12", materials_raw="Опрос", source=src),
    ]
    course.learning_outcomes = [
        LearningOutcome(text="знает", competence_codes=["УК-12", "ОПК-1"], source=src),
    ]
    doc = StoredDocument("d1", "s1", "rpd", course, "a.docx")
    renamed = course.competences[0].model_dump(mode="json") | {"code": "УК-1"}

    edits = _change_edits(
        [Edit(course_id="d1", path="competences/0", op="set", value=renamed)], {"d1": doc}
    )

    assert [(e.path, e.old, e.new) for e in edits[1:]] == [
        ("indicators/0/competence_code", "УК-12", "УК-1"),
        ("assessments/0/competence_code", "УК-12", "УК-1"),
        ("learning_outcomes/0/competence_codes", ["УК-12", "ОПК-1"], ["УК-1", "ОПК-1"]),
    ]


def test_removals_never_lose_document_content() -> None:
    row = SourceRef(file="a.docx", line=1, quote="| УК-12 способен | знает: поиск |")
    course = rpd(competences=["УК-12"])
    course.competences[0].source = row
    course.learning_outcomes = [
        LearningOutcome(kind="знает", text="поиск", source=row),
        LearningOutcome(kind="умеет", text="анализ", source=row),
    ]
    doc = StoredDocument("d1", "s1", "rpd", course, "a.docx")

    def remove(path: str) -> ChangeEdit:
        return ChangeEdit(document_id="d1", path=path, op="remove")

    # замена компетенции удалением и добавлением; её результаты — в той же строке
    replace_edits = [
        remove("competences/0"),
        ChangeEdit(document_id="d1", path="competences", op="append", new={"code": "УК-1"}),
        remove("learning_outcomes/0"),
        remove("learning_outcomes/1"),
    ]
    reasons = {p.label: p.reason for p in _document_patches(doc, replace_edits)}
    assert reasons["competences/0"].startswith("элемент заменён другим")
    assert reasons["learning_outcomes/0"].startswith("место в документе общее")
    assert reasons["learning_outcomes/1"].startswith("место в документе общее")

    # удаление одного результата: строку делят другие — вручную
    (patch,) = _document_patches(doc, [remove("learning_outcomes/0")])
    assert patch.reason and patch.reason.startswith("место в документе общее")


def test_program_findings_are_fixed_last_and_name_their_documents() -> None:
    def finding(fid: str, course: str | None) -> Finding:
        return Finding(
            id=fid,
            session_id="s1",
            run_id="r1",
            rule_id=fid,
            rule_title=fid,
            rule_set="cross_check",
            severity="error",
            fixable=True,
            document_id=course and f"doc:{course}",
            course=course,
            status="violation",
            message="нарушено",
        )

    groups = fix_groups([finding("p1", None), finding("p2", None), finding("f1", "Физика")])

    assert [[f.id for f in g] for g in groups] == [["f1"], ["p1", "p2"]]
    documents = [
        StoredDocument("c1", "s1", "characteristic", rpd(), "char.docx"),
        StoredDocument("c2", "s1", "characteristic", rpd(), "char_new.docx"),
        StoredDocument("r1", "s1", "rpd", rpd(), "a.docx"),
    ]
    # при двух характеристиках замечания программы — о последней загруженной
    assert _checked_documents(documents) == (
        "Замечания уровня программы относятся к документам: char_new.docx (course_id c2)."
    )


def test_new_goals_text_comes_from_the_user() -> None:
    draft = "Цель — изучить методы машинного обучения."
    goals = {"course_id": "doc:a.md", "path": "goals", "value": draft}
    asking = ask("Какие цели записать?", [draft])
    models = Models(
        orchestrator=[decision(kind="change", scope={"change_goal": "заменить цели физики"})],
        generator=[
            call("propose_change", edits=[goals], rationale="цели о борще"),  # придумал сам
            asking,
            call(
                "propose_change",
                edits=[{**goals, "answer_id": answer_id(asking)}],
                rationale="цели, которые выбрал пользователь",
            ),
        ],
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(title="Физика", goals="Борщ."))})
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    asked, _ = run(graph, make_input("r2", "замени цели физики"))

    rejected = models.calls("generator")[1][-1]
    assert isinstance(rejected, ToolMessage)
    assert "goals: новый текст не придумывай" in rejected.content
    assert asked.interrupts[0].value["options"] == [draft]
    confirm, _ = run(graph, Command(resume=draft))  # пользователь выбрал вариант генератора
    assert confirm.interrupts[0].value["type"] == "confirmation"
    assert f"стало «{draft}»" in confirm.interrupts[0].value["question"]


# --- правки без опоры: проверка кодом по данным и ответам ask_user ---------------------------


def _support_case():
    course = rpd(title="Физика", discipline_code="001863", competences=["УК-12"])
    # формулировка в документе — УК-1 по ФГОС: код ошибочный, компетенция та же
    course.competences[0].name = (
        "способен осуществлять поиск, критический анализ и синтез информации, применять "
        "системный подход для решения поставленных задач"
    )
    documents = {"d1": StoredDocument("d1", "s1", "rpd", course, "a.docx")}
    curriculum = StoredDocument(
        "p1", "s1", "plan", plan(entry("Физика", "001863", 6, ["ОПК-1"])), "plan.docx"
    )
    rules = select_rules(RULES_DIR, "02.03.02", empty_scope())
    history = [
        answer_message("q1", "УК-12", []),
        answer_message("q2", "УК-3", ["УК-3", "УК-4"]),
        answer_message("q3", "Цель — изучить физику.", []),
    ]
    return documents, curriculum, rules, history


def _problems(path, value, *, op="set", answer=None, old="УК-12", with_plan=False):
    documents, curriculum, rules, history = _support_case()
    if with_plan:
        documents = {**documents, "p1": curriculum}
    edit = ChangeEdit(document_id="d1", path=path, op=op, old=old, new=value)
    return unsupported_edits([edit], [answer], documents, rules, history)


def test_new_competence_code_needs_grounding() -> None:
    code = "competences/0/code"
    # формулировка компетенции совпадает с ФГОС для УК-1
    assert _problems(code, "УК-1") == []
    # УК-8 подобран по смыслу: ни в плане, ни по формулировке
    (problem,) = _problems(code, "УК-8")
    assert "код УК-8 не подтверждён (учебного плана нет" in problem
    (problem,) = _problems(code, "УК-8", with_plan=True)
    assert "в учебном плане у дисциплины его нет" in problem
    assert _problems(code, "ОПК-1", with_plan=True) == []  # код из строки учебного плана
    # код из ответа пользователя: выбранный вариант; «УК-12» — не «УК-1»
    assert _problems(code, "УК-3", answer="q2") == []
    assert _problems(code, "УК-8", answer="q1") != []
    assert _problems(code, "УК-8", answer="нет-такого") != []


def test_competence_is_removed_only_with_user_consent() -> None:
    (problem,) = _problems("competences/0", None, op="remove", old=None)
    assert "компетенцию не удаляй без согласия пользователя" in problem
    assert _problems("competences/0", None, op="remove", old=None, answer="q1") == []


def test_authored_text_must_be_the_user_answer() -> None:
    (problem,) = _problems("goals", "Цель — изучить физику.", old="Борщ.")
    assert "goals: новый текст не придумывай" in problem
    assert _problems("goals", "Цель — изучить физику.", old="Борщ.", answer="q3") == []
    (problem,) = _problems("goals", "Цель — изучить физику и химию.", old="Борщ.", answer="q3")
    assert "goals: текст не совпадает с ответом q3" in problem


def test_user_can_keep_a_target_finding_unfixed() -> None:
    keep = call(
        "propose_change",
        edits=[{"course_id": "doc:a.md", "path": "title", "value": "Физика (общая)"}],
        rationale="без трудоёмкости",
        skipped_finding_ids=[FID],
    )
    graph, deps, _ = setup(propose(4), keep)
    run(graph, make_input("r2", "исправь"))

    again, _ = run(graph, Command(resume="оставь 6, это верно"))

    # черновик без правки трудоёмкости принят: пропущенное замечание его не держит
    draft = [c for c in changes(graph, deps) if c.status == "draft"]
    assert [e.path for e in draft[0].edits] == ["title"]
    assert FID not in draft[0].finding_ids
    assert again.interrupts[0].value["type"] == "confirmation"


def two_edit_draft():
    edits = [
        {"course_id": "doc:a.md", "path": "credits", "value": 4},
        {"course_id": "doc:a.md", "path": "title", "value": "Физика (общая)"},
    ]
    return call("propose_change", edits=edits, rationale="как в таблице", finding_ids=[FID])


def test_dropping_part_of_the_draft_keeps_the_rest() -> None:
    drop = call("drop_edits", numbers=[1], reason="пользователь оставляет 6 з.е.")
    graph, deps, models = setup(two_edit_draft(), drop)
    run(graph, make_input("r2", "исправь"))

    again, nodes = run(graph, Command(resume="оставь 6"))

    assert nodes == ["ask_user", "apply_change", "generate", "confirm"]
    old, new = changes(graph, deps)
    assert old.status == "superseded"
    assert [e.path for e in new.edits] == ["title"]
    assert new.skipped_finding_ids == [FID] and new.finding_ids == []
    question = again.interrupts[0].value["question"]
    assert "1. Физика, название" in question and "«credits»" not in question
    assert "останется замечание «Трудоёмкость дисциплины совпадает" in question
    run(graph, Command(resume="Применить"))
    assert (document(deps).data.credits, document(deps).data.title) == (6, "Физика (общая)")


def test_declined_finding_is_shown_to_the_next_generator() -> None:
    drop = call("drop_edits", numbers=[1], reason="оставить 6")
    graph, _, models = setup(
        two_edit_draft(),
        drop,
        call(
            "propose_change",
            edits=[{"course_id": "doc:a.md", "path": "title", "value": "Физика (общая)"}],
            rationale="трудоёмкость пользователь оставил",
            skipped_finding_ids=[FID],
        ),
        orchestrator=[decision(kind="change", scope={"finding_ids": [FID]}) for _ in range(2)],
    )
    run(graph, make_input("r2", "исправь"))
    run(graph, Command(resume="оставь 6"))
    run(graph, Command(resume="Отклонить"))

    run(graph, make_input("r3", "Применить"))

    request = models.calls("generator")[2][-1].content
    assert f"Пользователь раньше просил не исправлять замечания: {FID}" in request


def test_explanation_without_draft_goes_to_the_question_comment() -> None:
    graph, _, models = setup(
        ask("Какая трудоёмкость верная?", ["4", "6"]),
        call("explain_draft", answer="Нужно знать трудоёмкость."),
        call("ask_user", question="Какая верная?", options=["4", "6"], comment="Из таблицы."),
    )
    run(graph, make_input("r2", "исправь"))

    again, _ = run(graph, Command(resume="зачем вы спрашиваете?"))

    refused = models.calls("generator")[2][-1]
    assert isinstance(refused, ToolMessage) and "comment вызова ask_user" in refused.content
    assert again.interrupts[0].value["question"] == "Из таблицы.\n\nКакая верная?"


GOALS_RULE = """\
- id: cross-check-goals
  title: Цели согласуются с результатами
  rule_set: cross_check
  applies_to: course
  doc_kinds: [discipline]
  method: llm
  criterion: Цели и результаты обучения об одной дисциплине.
  fields: [goals]
  severity: warning
  fixable: true
"""


@pytest.mark.parametrize("from_user", [True, False])
def test_llm_violation_of_user_text_is_a_warning(tmp_path, from_user: bool) -> None:
    (tmp_path / "cross_check.yaml").write_text(GOALS_RULE, encoding="utf-8")
    quote = [{"document": "a.md", "quote": "научить готовить борщ"}]
    models = Models(
        checker=[call("CheckerAnswer", satisfied=False, explanation="о кулинарии", quotes=quote)],
        reviewer=[call("ReviewerVerdict", confirm=True, reason="верно")],
    )
    _, deps = make_graph(models, rules_dir=tmp_path)
    doc = StoredDocument(
        "d1", "s1", "rpd", rpd(goals="Борщ."), "a.md", text="Цель — научить готовить борщ."
    )
    edit = ChangeEdit(document_id="d1", path="goals", old="Борщ.", new="Суп.")
    paths = ["goals"] if from_user else []

    review = asyncio.run(
        review_draft(
            deps, "s1", "r1", load_rules(tmp_path, []), [doc], [edit], [], user_paths=paths
        )
    )

    warning = "после правки будет нарушено «Цели согласуются с результатами»"
    if from_user:
        assert review.problems == [] and any(warning in c for c in review.consequences)
    else:
        assert review.problems and "после правки нарушено" in review.problems[0]


def test_draft_text_is_accepted_by_the_code_button() -> None:
    draft = "Цель — изучить методы машинного обучения."
    asking = call("ask_user", question="Подходит такой текст целей?", draft=draft)
    goals = {"course_id": "doc:a.md", "path": "goals", "value": draft}
    models = Models(
        orchestrator=[decision(kind="change", scope={"change_goal": "заменить цели физики"})],
        generator=[
            asking,
            call(
                "propose_change",
                edits=[{**goals, "answer_id": answer_id(asking)}],
                rationale="цели, которые принял пользователь",
            ),
        ],
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(title="Физика", goals="Борщ."))})
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    asked, _ = run(graph, make_input("r2", "возьми цели из РПД по ML"))

    pending = asked.interrupts[0].value
    assert pending["options"] == ["Принять текст"]
    assert pending["question"] == f"Подходит такой текст целей?\n\n«{draft}»"
    confirm, _ = run(graph, Command(resume="Принять текст"))
    reply = models.calls("generator")[1][-1]
    assert reply.artifact == {"answer": draft, "option": True}
    assert confirm.interrupts[0].value["type"] == "confirmation"


@pytest.mark.parametrize(
    ("leak", "call_id"),
    [
        ("doc:a.md", None),
        ("cross-check-rpd-credits-vs-workload-table", None),
        ("call_7", "call_7"),
    ],
)
def test_ask_user_draft_rejects_internal_identifiers(leak: str, call_id: str | None) -> None:
    rejected = ask("Предлагаю следующую цель. Подходит ли она?", draft=f"Цель для {leak}")
    if call_id is not None:
        rejected.tool_calls[0]["id"] = call_id
    accepted = ask("Предлагаю следующую цель. Подходит ли она?", draft="Цель — изучить физику.")
    models = Models(
        orchestrator=[decision(kind="change", scope={"change_goal": "заменить цели физики"})],
        generator=[rejected, accepted],
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(title="Физика", goals="Борщ."))})
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    paused, _ = run(graph, make_input("r2", "предложи цели физики"))

    feedback = models.calls("generator")[1][-1]
    assert isinstance(feedback, ToolMessage)
    assert "Вопрос не задан" in feedback.content
    assert f"служебные имена: {leak}" in feedback.content
    pending = paused.interrupts[0].value
    assert paused.values["pending"]["draft"] == "Цель — изучить физику."
    assert leak not in pending["question"]


@pytest.mark.parametrize(
    "draft",
    [
        (
            "Цель — сформировать умение применять методы анализа (credits, goals, title, code "
            "— термины предметной области)."
        ),
        (
            "Цель — изучить требования ФГОС ВО 02.03.02 (приказ № 808 от 23.08.2017, п. 2.1) "
            "и УК-1: не менее 6 з.е., 30 часов, 01.09.2026."
        ),
        "Цель — научить вычислять f(x) = x^2 + 2x + 1, a/b и предел x_1 → 0.",
    ],
)
def test_ask_user_draft_allows_legitimate_prose(draft: str) -> None:
    asking = ask("Предлагаю следующую цель. Подходит ли она?", options=["Изменить"], draft=draft)
    models = Models(
        orchestrator=[decision(kind="change", scope={"change_goal": "заменить цели физики"})],
        generator=[asking],
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(title="Физика", goals="Борщ."))})
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    paused, _ = run(graph, make_input("r2", "предложи цели физики"))

    pending = paused.interrupts[0].value
    assert pending["question"] == f"Предлагаю следующую цель. Подходит ли она?\n\n«{draft}»"
    assert paused.values["pending"]["draft"] == draft
    assert pending["options"] == ["Принять текст", "Изменить"]


@pytest.mark.parametrize("call_id", ["2", "2026"])
def test_ask_user_draft_ignores_numeric_tool_call_id(call_id: str) -> None:
    draft = "Цель — изучить раздел 2, 2026 год, 2 з.е. и п. 2.1."
    asking = ask("Предлагаю следующую цель. Подходит ли она?", draft=draft)
    asking.tool_calls[0]["id"] = call_id
    models = Models(
        orchestrator=[decision(kind="change", scope={"change_goal": "заменить цели физики"})],
        generator=[asking],
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(title="Физика", goals="Борщ."))})
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    paused, _ = run(graph, make_input("r2", "предложи цели физики"))

    pending = paused.interrupts[0].value
    assert paused.values["pending"]["draft"] == draft
    assert pending["options"] == ["Принять текст"]


def test_plan_is_not_changed_without_user() -> None:
    from graph_helpers import entry, plan

    from edu_doc_agent.orchestration.draft import unsupported_edits

    curriculum = StoredDocument(
        "p1", "s1", "plan", plan(entry("Физика", "001863", 6, ["УК-1"])), "plan.docx"
    )
    edit = ChangeEdit(document_id="p1", path="entries/0/credits", old=6, new=8)

    (problem,) = unsupported_edits([edit], [None], {"p1": curriculum}, [], [])

    assert "учебный план — источник истины, его не меняй" in problem


def test_internal_names_in_user_texts() -> None:
    from edu_doc_agent.orchestration.draft import internal_names
    from edu_doc_agent.validation.catalog import load_rule_file

    rules = load_rule_file(RULES_DIR / "fgos" / "02.03.02.yaml")
    documents = [StoredDocument("74a84e29051e3008", "s1", "rpd", rpd(title="Физика"), "a.md")]
    text = (
        "Правило fgos-02.03.02-uk-codes: итоговая строка (is_total: true) 6 з.е., "
        "в поле «credits» — 8; документ 74a84e29051e3008."
    )

    found = internal_names([text], rules, documents)

    assert found == ["74a84e29051e3008", "credits", "fgos-02.03.02-uk-codes", "is_total"]
    assert (
        internal_names(["Итог таблицы трудоёмкости — 6 з.е., в разделе 1.3 — 8."], rules, documents)
        == []
    )


@pytest.mark.parametrize("satisfied", [True, False])
def test_llm_finding_is_removed_only_when_the_draft_passes(tmp_path, satisfied: bool) -> None:
    from edu_doc_agent.orchestration.corrected import apply_draft
    from edu_doc_agent.orchestration.stores import Change

    (tmp_path / "cross_check.yaml").write_text(GOALS_RULE, encoding="utf-8")
    quote = [] if satisfied else [{"document": "a.md", "quote": "научить готовить борщ"}]
    models = Models(
        checker=[call("CheckerAnswer", satisfied=satisfied, explanation="…", quotes=quote)],
        reviewer=[call("ReviewerVerdict", confirm=True, reason="верно")],
    )
    _, deps = make_graph(models, rules_dir=tmp_path)
    doc = StoredDocument(
        "d1", "s1", "rpd", rpd(goals="Борщ."), "a.md", text="Цель — научить готовить борщ."
    )
    edit = ChangeEdit(document_id="d1", path="goals", old="Борщ.", new="Суп.")
    rules = load_rules(tmp_path, [])
    review = asyncio.run(
        review_draft(deps, "s1", "r1", rules, [doc], [edit], [], user_paths=["goals"])
    )
    fid = "cross-check-goals:d1"
    assert review.passed == ([fid] if satisfied else [])

    finding = Finding(
        id=fid,
        session_id="s1",
        run_id="r1",
        rule_id="cross-check-goals",
        rule_title="Цели согласуются с результатами",
        rule_set="cross_check",
        severity="warning",
        fixable=True,
        method="llm",
        document_id="d1",
        course="Физика",
        status="violation",
        message="цели о кулинарии",
    )
    asyncio.run(deps.stores.save_document(doc))
    asyncio.run(deps.stores.save_findings("s1", [finding]))
    change = Change(
        id="c1",
        session_id="s1",
        run_id="r1",
        goal="",
        edits=[edit],
        verified_finding_ids=review.passed,
    )

    open_ids, _ = asyncio.run(apply_draft(deps, "s1", "r1", change, None, [fid]))

    # нарушение подтверждено (текст дал пользователь) — замечание остаётся
    assert (fid in open_ids) is not satisfied
    assert bool(asyncio.run(deps.stores.get_findings("s1", [fid]))) is not satisfied


def test_second_edit_finds_its_place_in_the_corrected_file(tmp_path) -> None:
    from edu_doc_agent.orchestration.corrected import apply_draft
    from edu_doc_agent.orchestration.stores import Change

    original = Document()
    original.add_paragraph("Освоить механику.")
    buffer = io.BytesIO()
    original.save(buffer)
    storage = LocalFileStorage(tmp_path)
    key = asyncio.run(
        storage.save(session_id="s1", doc_id="a", filename="a.docx", content=buffer.getvalue())
    )
    source = SourceRef(file="a.docx", line=1, quote="Освоить механику.")
    course = rpd(title="Физика", goals="Освоить механику.", sources={"goals": source})
    _, deps = make_graph(Models(), storage=storage)
    asyncio.run(
        deps.stores.save_document(
            StoredDocument(
                "d1", "s1", "rpd", course, "a.docx", text="Освоить механику.", storage_key=key
            )
        )
    )

    steps = [("Освоить механику.", "Освоить оптику."), ("Освоить оптику.", "Освоить акустику.")]
    for i, (old, new) in enumerate(steps):
        edit = ChangeEdit(document_id="d1", path="goals", old=old, new=new)
        change = Change(id=f"c{i}", session_id="s1", run_id="r1", goal="", edits=[edit])
        _, files = asyncio.run(apply_draft(deps, "s1", "r1", change, None, []))

    content = asyncio.run(storage.read(files[0]["storage_key"]))
    assert Document(io.BytesIO(content)).paragraphs[0].text == "Освоить акустику."
    stored = asyncio.run(deps.stores.get_document("s1", "d1"))
    assert stored.text == "Освоить акустику."
    assert stored.data.sources["goals"].quote == "Освоить акустику."
    note = asyncio.run(deps.stores.get_change("s1", "c1")).document_notes
    assert note == ["a (исправлено).docx: перенесено правок 1 из 1"]


def test_whole_list_edit_is_checked_per_element() -> None:
    documents, _, _, _ = _support_case()
    competences = documents["d1"].data.model_dump(mode="json")["competences"]
    guessed = [{**competences[0], "code": "УК-8"}]
    (problem,) = _problems("competences", guessed, old=competences)
    assert "competences/0: код УК-8 не подтверждён" in problem
    shrunk, removed = _problems("competences", [], old=competences)  # список без компетенции
    assert "правка заменяет весь список «компетенции» и убирает элементов: 1" in shrunk
    assert "компетенцию не удаляй без согласия пользователя" in removed

    outcomes = [{"text": "Знать физику.", "competence_codes": ["УК-1"]}]
    invented = [{**outcomes[0], "text": "Знать оптику."}]
    (problem,) = _problems("learning_outcomes", invented, old=outcomes)
    assert "learning_outcomes/0: новый текст не придумывай" in problem
    # текст элемента — из ответа пользователя
    answered = [{**outcomes[0], "text": "Цель — изучить физику."}]
    assert _problems("learning_outcomes", answered, old=outcomes, answer="q3") == []


def test_whole_list_code_rename_requires_a_targeted_edit() -> None:
    documents, _, _, _ = _support_case()
    old = documents["d1"].data.model_dump(mode="json")["competences"]
    renamed = {**old[0], "code": "УК-1"}

    # Код подтверждён ФГОС, но замена всего списка не обновляет ссылки на него.
    (problem,) = _problems("competences", [renamed], old=old)
    assert "competences/0/code (set)" in problem
    assert _problems("competences/0", renamed, old=old[0]) == []
    assert _problems("competences/0/code", "УК-1") == []
    assert _problems("competences", [{**old[0], "name": "Уточнение"}], old=old) == []


def test_same_quote_in_two_profiles_edits_only_its_row() -> None:
    from edu_doc_agent.orchestration.corrected import _synced

    text = "| СТАНДАРТ |\n| 1 | 34 | 45 |\n| ТОП |\n| 1 | 34 | 45 |"
    course = rpd(workload_table=[row(1, 2, 34, 45), row(1, 2, 34, 45)])
    for item, line in zip(course.workload_table, (2, 4), strict=True):
        item.source = SourceRef(file="a.docx", line=line, quote="| 1 | 34 | 45 |")
    doc = StoredDocument("d1", "s1", "rpd", course, "a.docx", text=text)
    edit = ChangeEdit(
        document_id="d1",
        path="workload_table/1/contact_hours/лекции",
        old=34,
        new=33,
    )

    (patch,) = _patches(doc, edit)
    synced = _synced(doc, [patch], [patch.label])

    assert (patch.occurrence, patch.line) == ((1, 2), 4)
    assert synced.text == "| СТАНДАРТ |\n| 1 | 34 | 45 |\n| ТОП |\n| 1 | 33 | 45 |"
    quotes = [r.source.quote for r in synced.data.workload_table]
    assert quotes == ["| 1 | 34 | 45 |", "| 1 | 33 | 45 |"]


def test_new_competence_is_added_to_the_corrected_file(tmp_path) -> None:
    from edu_doc_agent.orchestration.corrected import apply_draft
    from edu_doc_agent.orchestration.stores import Change

    original = Document()
    table = original.add_table(rows=0, cols=2)
    for code, name in (("УК-1", "способен к поиску"), ("ОПК-1", "способен применять")):
        cells = table.add_row().cells
        cells[0].text, cells[1].text = code, name
    original.add_paragraph("Цели: освоить физику.")
    buffer = io.BytesIO()
    original.save(buffer)
    storage = LocalFileStorage(tmp_path)
    key = asyncio.run(
        storage.save(session_id="s1", doc_id="a", filename="a.docx", content=buffer.getvalue())
    )
    text = "| УК-1 | способен к поиску |\n| ОПК-1 | способен применять |\nЦели: освоить физику."
    course = rpd(title="Физика", competences=["УК-1", "ОПК-1"], goals="освоить физику.")
    for i, (competence, name) in enumerate(
        zip(course.competences, ("способен к поиску", "способен применять"), strict=True)
    ):
        competence.name = name
        competence.source = SourceRef(file="a.docx", line=i + 1, quote=text.split("\n")[i])
    course.sources["goals"] = SourceRef(file="a.docx", line=3, quote="Цели: освоить физику.")
    _, deps = make_graph(Models(), storage=storage)
    asyncio.run(
        deps.stores.save_document(
            StoredDocument("d1", "s1", "rpd", course, "a.docx", text=text, storage_key=key)
        )
    )
    new = {"code": "ОПК-2", "name": "способен анализировать"}
    edit = ChangeEdit(document_id="d1", path="competences", op="append", new=new)
    change = Change(id="c1", session_id="s1", run_id="r1", goal="", edits=[edit])

    _, files = asyncio.run(apply_draft(deps, "s1", "r1", change, None, []))

    content = asyncio.run(storage.read(files[0]["storage_key"]))
    rows = [[c.text for c in r.cells] for r in Document(io.BytesIO(content)).tables[0].rows]
    assert rows[-1] == ["ОПК-2", "способен анализировать"]
    stored = asyncio.run(deps.stores.get_document("s1", "d1"))
    assert stored.text.split("\n")[2] == "| ОПК-2 | способен анализировать |"
    added = stored.data.competences[2].source
    assert (added.line, added.quote) == (3, "| ОПК-2 | способен анализировать |")
    assert stored.data.sources["goals"].line == 4  # строка ниже сдвинулась
    note = asyncio.run(deps.stores.get_change("s1", "c1")).document_notes
    assert note == ["a (исправлено).docx: перенесено правок 1 из 1"]


def test_missing_section_is_added_from_the_user_text(tmp_path) -> None:
    from edu_doc_agent.orchestration.corrected import apply_draft
    from edu_doc_agent.orchestration.stores import Change

    original = Document()
    original.add_heading("1. Цели и задачи", level=1)
    original.add_paragraph("Освоить физику.")
    original.add_heading("2. Литература", level=1)
    original.add_paragraph("Учебник.")
    buffer = io.BytesIO()
    original.save(buffer)
    storage = LocalFileStorage(tmp_path)
    key = asyncio.run(
        storage.save(session_id="s1", doc_id="a", filename="a.docx", content=buffer.getvalue())
    )
    text = "# 1. Цели и задачи\n\nОсвоить физику.\n\n# 2. Литература\n\nУчебник."
    course = rpd(title="Физика", goals="Освоить физику.")
    course.sources["goals"] = SourceRef(file="a.docx", line=3, quote="Освоить физику.")
    doc = StoredDocument("d1", "s1", "rpd", course, "a.docx", text=text, storage_key=key)
    _, deps = make_graph(Models(), storage=storage)
    asyncio.run(deps.stores.save_document(doc))
    rules = [r for r in select_rules(RULES_DIR, None, empty_scope()) if r.method == "code"]
    fid = "spbu-rpd-assessment:d1"
    body = "Контрольная работа и экзамен.\nМетодические материалы — на странице курса."
    section = {"title": "Оценочные средства и методические материалы", "text": body}
    edit = ChangeEdit(
        document_id="d1",
        path="sections",
        op="add_section",
        new={**section, "after": "Цели и задачи"},
    )

    # текст раздела — авторский: только из ответа пользователя
    (problem,) = unsupported_edits([edit], [None], {"d1": doc}, rules, [])
    assert "sections: новый текст не придумывай" in problem
    history = [answer_message("q1", body, [])]
    assert unsupported_edits([edit], ["q1"], {"d1": doc}, rules, history) == []

    review = asyncio.run(review_draft(deps, "s1", "r1", rules, [doc], [edit], [fid]))
    assert review.problems == []
    assert any(
        "будет снято замечание «В РПД и РПП есть оценочные" in c for c in review.consequences
    )

    change = Change(id="c1", session_id="s1", run_id="r1", goal="", edits=[edit])
    open_ids, files = asyncio.run(apply_draft(deps, "s1", "r1", change, None, [fid]))

    assert fid not in open_ids
    content = asyncio.run(storage.read(files[0]["storage_key"]))
    paragraphs = [p.text for p in Document(io.BytesIO(content)).paragraphs]
    assert paragraphs == [
        "1. Цели и задачи",
        "Освоить физику.",
        "Оценочные средства и методические материалы",
        "Контрольная работа и экзамен.",
        "Методические материалы — на странице курса.",
        "2. Литература",
        "Учебник.",
    ]
    stored = asyncio.run(deps.stores.get_document("s1", "d1"))
    assert "# Оценочные средства и методические материалы" in stored.text
    assert stored.data.sources["goals"].line == 3  # раздел ниже цели: строка не сдвинулась


def test_new_item_is_shown_with_field_titles() -> None:
    new = {"name": "Петрова Анна", "degree": "к.т.н.", "position": "доцент", "source": {}}
    added = ChangeEdit(document_id="d1", path="developers", op="append", new=new)
    hours = ChangeEdit(document_id="d1", path="workload_table/0/semester", old=3, new=2)

    assert edit_text(added, {"d1": "Физика"}) == (
        "Физика, разработчики: добавить «ФИО: Петрова Анна; учёная степень: к.т.н.; "
        "должность: доцент»"
    )
    assert edit_text(hours, {"d1": "Физика"}) == (
        "Физика, таблица трудоёмкости, строка 1, семестр: было «3», стало «2»"
    )


def test_answer_ids_and_check_statuses_are_internal_names() -> None:
    from edu_doc_agent.orchestration.draft import internal_names

    text = "Текст пользователя (answer_id: chatcmpl-tool-a93); статус not_checked, fixable: false."

    found = internal_names([text], [], [], ids=["chatcmpl-tool-a93"])

    assert found == ["answer_id", "chatcmpl-tool-a93", "fixable", "not_checked"]


def test_total_row_semester_is_not_changed() -> None:
    course = rpd(workload_table=[row(3, 2, 30, 31), row(None, 2, 30, 31)])
    documents = {"d1": StoredDocument("d1", "s1", "rpd", course, "a.docx")}

    def problems(path: str) -> list[str]:
        edit = ChangeEdit(document_id="d1", path=path, old=None, new=2)
        return unsupported_edits([edit], [None], documents, [], [])

    (problem,) = problems("workload_table/1/semester")
    assert "итоговая строка таблицы трудоёмкости, семестра у неё нет" in problem
    assert problems("workload_table/0/semester") == []


def _two_competences(tmp_path):
    """РПД с компетенциями УК-1 и ОПК-1 — каждая в своей строке таблицы DOCX."""
    original = Document()
    table = original.add_table(rows=0, cols=2)
    for code, name in (("УК-1", "способен к поиску"), ("ОПК-1", "способен применять")):
        cells = table.add_row().cells
        cells[0].text, cells[1].text = code, name
    buffer = io.BytesIO()
    original.save(buffer)
    storage = LocalFileStorage(tmp_path)
    key = asyncio.run(
        storage.save(session_id="s1", doc_id="a", filename="a.docx", content=buffer.getvalue())
    )
    text = "| УК-1 | способен к поиску |\n| ОПК-1 | способен применять |"
    course = rpd(competences=["УК-1", "ОПК-1"])
    for i, competence in enumerate(course.competences):
        competence.name = ("способен к поиску", "способен применять")[i]
        competence.source = SourceRef(file="a.docx", line=i + 1, quote=text.split("\n")[i])
    doc = StoredDocument("d1", "s1", "rpd", course, "a.docx", text=text, storage_key=key)
    return storage, doc


def test_replacing_an_item_by_remove_and_append(tmp_path) -> None:
    from edu_doc_agent.orchestration.corrected import apply_draft
    from edu_doc_agent.orchestration.stores import Change

    storage, doc = _two_competences(tmp_path)
    _, deps = make_graph(Models(), storage=storage)
    asyncio.run(deps.stores.save_document(doc))
    edits = [
        ChangeEdit(document_id="d1", path="competences/0", op="remove"),
        ChangeEdit(
            document_id="d1",
            path="competences",
            op="append",
            new={"code": "ОПК-2", "name": "способен анализировать"},
        ),
    ]
    change = Change(id="c1", session_id="s1", run_id="r1", goal="", edits=edits)

    _, files = asyncio.run(apply_draft(deps, "s1", "r1", change, None, []))

    content = asyncio.run(storage.read(files[0]["storage_key"]))
    rows = [[c.text for c in r.cells] for r in Document(io.BytesIO(content)).tables[0].rows]
    assert rows == [["ОПК-1", "способен применять"], ["ОПК-2", "способен анализировать"]]
    stored = asyncio.run(deps.stores.get_document("s1", "d1"))
    assert [c.code for c in stored.data.competences] == ["ОПК-1", "ОПК-2"]
    assert stored.data.competences[1].source.quote == "| ОПК-2 | способен анализировать |"


def test_retry_after_a_failed_apply_does_not_apply_twice(tmp_path) -> None:
    from edu_doc_agent.orchestration.corrected import apply_draft
    from edu_doc_agent.orchestration.stores import Change

    storage, doc = _two_competences(tmp_path)

    class FailsOnce(LocalFileStorage):
        failed = False

        async def save(self, **kwargs):
            if not FailsOnce.failed:
                FailsOnce.failed = True
                raise OSError("диск переполнен")
            return await super().save(**kwargs)

    flaky = FailsOnce(tmp_path)
    _, deps = make_graph(Models(), storage=flaky)
    asyncio.run(deps.stores.save_document(doc))
    edits = [ChangeEdit(document_id="d1", path="competences/0", op="remove")]
    change = Change(id="c1", session_id="s1", run_id="r1", goal="", edits=edits)
    with pytest.raises(OSError):
        asyncio.run(apply_draft(deps, "s1", "r1", change, None, []))

    # повтор (воркер упал): данные уже записаны первой попыткой, но удаление — одно
    _, files = asyncio.run(apply_draft(deps, "s1", "r1", change, None, []))
    again, files_again = asyncio.run(apply_draft(deps, "s1", "r1", change, None, []))

    stored = asyncio.run(deps.stores.get_document("s1", "d1"))
    assert [c.code for c in stored.data.competences] == ["ОПК-1"]
    assert files_again == files  # применённое изменение отдаёт сохранённый итог
    assert asyncio.run(deps.stores.get_change("s1", "c1")).status == "applied"


@pytest.mark.parametrize(
    ("path", "value", "op"),
    [
        ("/goals", "Придуманная цель.", "set"),  # путь с «/» — то же поле
        ("goals", "", "set"),  # стереть авторский текст
        ("learning_outcomes/0", None, "remove"),
        ("learning_outcomes/0/competence_codes", "УК-9", "append"),
        ("learning_outcomes/0/competence_codes", ["УК-9"], "set"),
        ("assessments/0/competence_code", "УК-9", "set"),
    ],
)
def test_edits_without_support_are_refused(path: str, value, op: str) -> None:
    from edu_doc_agent.extraction.models import AssessmentLink

    course = rpd(goals="Освоить физику.", competences=["УК-1"])
    course.learning_outcomes = [
        LearningOutcome(kind="знает", text="поиск", competence_codes=["УК-1"], source=SRC_A)
    ]
    course.assessments = [
        AssessmentLink(competence_code="УК-1", materials_raw="Тест", source=SRC_A)
    ]
    documents = {"d1": StoredDocument("d1", "s1", "rpd", course, "a.docx")}
    data = course.model_dump(mode="json")
    old = None if op == "append" else get_value(data, path.strip("/"))
    edit = ChangeEdit(document_id="d1", path=path, op=op, old=old, new=value)

    assert unsupported_edits([edit], [None], documents, [], []) != []


def test_plan_edit_needs_the_value_in_the_answer() -> None:
    curriculum = StoredDocument(
        "p1", "s1", "plan", plan(entry("Физика", "001863", 4, ["УК-1"])), "plan.docx"
    )
    edit = ChangeEdit(document_id="p1", path="entries/0/credits", old=4, new=5)
    history = [
        answer_message("q1", "цели оставьте как есть", []),
        answer_message("q2", "в плане 5 з.е.", []),
    ]

    assert unsupported_edits([edit], ["q1"], {"p1": curriculum}, [], history) != []
    assert unsupported_edits([edit], ["q2"], {"p1": curriculum}, [], history) == []


def test_new_place_inside_a_violated_program_rule_is_a_problem() -> None:
    before = "- РПД: коды, которых нет в «план»: УК-20\n- УКБ-1: название в «РПД» отличается"
    after = "- УКБ-1: название в «РПД» отличается\n- УК-2: название в «РПД» отличается от «план»"
    assert new_places(before, after) == ["УК-2: название в «РПД» отличается от «план»"]
    # список того же места сократился — не новое место
    assert new_places("- не загружены РПД: А; Б", "- не загружены РПД: А") == []


def test_goals_request_does_not_rewrite_learning_outcomes() -> None:
    """«Замени цели» в РПД без раздела целей: правка всех результатов обучения одним
    элементом не принимается — ни поле, ни сокращение списка."""
    course = rpd()
    documents = {"d1": StoredDocument("d1", "s1", "rpd", course, "a.docx")}
    old = [{"kind": "умеет", "text": "строить речь"}, {"kind": "владеет", "text": "методами"}]
    edit = ChangeEdit(
        document_id="d1", path="learning_outcomes", old=old, new=[{"text": "Новые цели."}]
    )

    problems = unsupported_edits(
        [edit], [None], documents, [], [], request="Замени цели дисциплины на: «Новые цели.»"
    )

    assert any("пользователь просит изменить «цели дисциплины» (goals)" in p for p in problems)
    assert any("убирает элементов: 1" in p for p in problems)
    goals = ChangeEdit(document_id="d1", path="goals", old=None, new="Новые цели.")
    assert not any(
        "просит изменить" in p
        for p in unsupported_edits([goals], [None], documents, [], [], request="Замени цели")
    )


def test_section_that_already_exists_is_not_added_again() -> None:
    course = rpd(goals="Целью курса является логика.")
    course.sources["goals"] = SourceRef(
        file="a.docx", section="1.1. Цели и задачи учебных занятий", line=3
    )
    text = "# Раздел 1\n## 1.1. Цели и задачи учебных занятий\nЦелью курса является логика."
    documents = {"d1": StoredDocument("d1", "s1", "rpd", course, "a.docx", text=text)}
    section = {"title": "1.1. Цели и задачи учебных занятий", "text": "Новые цели."}
    edit = ChangeEdit(document_id="d1", path="sections", op="add_section", new=section)

    problems = unsupported_edits([edit], ["q1"], documents, [], [])

    assert any("уже есть, новый не добавляй: измени поле goals (set)" in p for p in problems)


def test_goals_section_under_another_title_is_not_added() -> None:
    """Раздел целей не прочитан (текст оформлен заголовками), но он в документе есть:
    «Цели дисциплины» вторым разделом не добавляется."""
    text = "# Раздел 1\n## 1.1. Цели и задачи учебных занятий\n## Целью курса является логика."
    documents = {"d1": StoredDocument("d1", "s1", "rpd", rpd(), "a.docx", text=text)}
    section = {"title": "Цели дисциплины", "text": "Новые цели."}
    edit = ChangeEdit(document_id="d1", path="sections", op="add_section", new=section)

    problems = unsupported_edits([edit], ["q1"], documents, [], [])

    assert any(
        "«1.1. Цели и задачи учебных занятий» в документе уже есть" in p
        and "измени поле goals (set)" in p
        for p in problems
    )


# --- выбор правок черновика (галочки) ---------------------------------------------------------


def test_dependent_edits_are_one_group() -> None:
    """Переименование кода со ссылками и правки одного элемента — одна группа; остальное —
    по одной правке; новые элементы — каждый свой."""
    edit = lambda path, old, new, op="set": ChangeEdit(  # noqa: E731
        document_id="d1", path=path, old=old, new=new, op=op
    )
    edits = [
        edit("credits", 8, 6),
        edit("competences/0/code", "УК-12", "УК-1"),
        edit("competences/0/name", "старое", "новое"),
        edit("indicators/2/competence_code", "УК-12", "УК-1"),
        edit("learning_outcomes/1/competence_codes", ["УК-12", "ОПК-1"], ["УК-1", "ОПК-1"]),
        edit("indicators/3/competence_code", "ОПК-2", "ОПК-1"),  # не ссылка на переименование
        edit("competences", None, {"code": "ОПК-3"}, op="append"),
        edit("competences", None, {"code": "ОПК-4"}, op="append"),
    ]

    assert edit_groups(edits) == [[0], [1, 2, 3, 4], [5], [6], [7]]


@pytest.mark.parametrize(
    ("answer", "groups"),
    [
        ("Применить выбранные: 1, 3", [1, 3]),
        ("применить выбранные 3 и 1", [1, 3]),
        ("Применить выбранные:", []),
        ("Применить выбранные: 1, но без обоснования", None),  # свой текст — генератору
        ("Применить", None),
    ],
)
def test_selected_groups_from_the_answer(answer: str, groups: list[int] | None) -> None:
    assert selected_groups(answer) == groups


def selection_draft():
    """Черновик из двух независимых правок (трудоёмкость, название) ждёт подтверждения."""
    graph, deps, models = setup(two_edit_draft())
    paused, _ = run(graph, make_input("r2", "исправь"))
    return graph, deps, models, paused


def test_confirmation_lists_edit_groups_for_selection() -> None:
    _, _, _, paused = selection_draft()

    pending = paused.interrupts[0].value
    assert pending["edits"] == [
        "Физика, трудоёмкость, з.е.: было «6», стало «4»",
        "Физика, название: было «Физика», стало «Физика (общая)»",
    ]
    assert "ответьте «Применить выбранные: 1»" in pending["question"]
    assert "\n\nОбоснование: как в таблице\n\nПоследствия:" in pending["question"]
    # одна правка — выбирать нечего
    graph, _, _ = setup(propose(4))
    single, _ = run(graph, make_input("r2", "исправь"))
    assert "edits" not in single.interrupts[0].value


def test_selected_edits_are_applied_by_code() -> None:
    graph, deps, models, _ = selection_draft()
    calls = len(models.calls("generator"))

    done, nodes = run(graph, Command(resume="Применить выбранные: 1"))

    assert nodes == ["ask_user", "apply_change", "reporter", "remember"]
    assert len(models.calls("generator")) == calls  # выбор обработал код, без генератора
    assert (document(deps).data.credits, document(deps).data.title) == (4, "Физика")
    statuses = sorted(c.status for c in changes(graph, deps))
    assert statuses == ["applied", "superseded"]
    reply = done.values["reply"]
    applied = reply.split("Изменение: внесено в данные.\n")[1]
    assert applied.startswith("1. Физика, трудоёмкость, з.е.: было «6», стало «4»")
    assert "название" not in applied


def test_second_group_keeps_its_number_in_the_report() -> None:
    graph, deps, _, _ = selection_draft()

    done, _ = run(graph, Command(resume="Применить выбранные: 2"))

    assert (document(deps).data.credits, document(deps).data.title) == (6, "Физика (общая)")
    applied = done.values["reply"].split("Изменение: внесено в данные.\n")[1]
    assert applied.startswith("- Правка №2. Физика (общая), название")


def test_nonconsecutive_group_numbers_survive_markdown_lists() -> None:
    draft = two_edit_draft()
    draft.tool_calls[0]["args"]["edits"].append(
        {"course_id": "doc:a.md", "path": "discipline_code", "value": "001863"}
    )
    graph, _, _ = setup(draft)
    paused, _ = run(graph, make_input("r2", "исправь"))
    assert "ответьте «Применить выбранные: 1, 3»" in paused.interrupts[0].value["question"]

    done, _ = run(graph, Command(resume="Применить выбранные: 1, 3"))

    applied = done.values["reply"].split("Изменение: внесено в данные.\n")[1]
    assert "- Правка №1. Физика, трудоёмкость" in applied
    assert "- Правка №3. Физика" in applied
    assert "название" not in applied


def test_oversized_group_number_repeats_confirmation_without_applying_valid_numbers() -> None:
    graph, deps, models, paused = selection_draft()
    calls = len(models.calls("generator"))

    again, _ = run(graph, Command(resume="Применить выбранные: 1, " + "9" * 5000))

    pending = again.interrupts[0].value
    assert pending["question"].startswith("В черновике правки с номерами 1–2.")
    assert pending["change_id"] == paused.interrupts[0].value["change_id"]
    assert len(models.calls("generator")) == calls
    assert document(deps).data.credits == 6


def test_all_selected_is_apply_and_none_asks_again() -> None:
    graph, deps, _, _ = selection_draft()
    run(graph, Command(resume="Применить выбранные: 1, 2"))
    assert [c.status for c in changes(graph, deps)] == ["applied"]

    # без номеров — не отказ: пользователь мог иметь в виду «внести»; отказ — кнопкой
    for answer in ("Применить выбранные:", "применить выбранные"):
        graph, deps, _, _ = selection_draft()
        again, _ = run(graph, Command(resume=answer))
        assert again.interrupts[0].value["question"].startswith("Отметьте номера правок")
        assert [c.status for c in changes(graph, deps)] == ["draft"]


def test_wrong_selection_shows_the_draft_again() -> None:
    graph, deps, _, _ = selection_draft()

    again, nodes = run(graph, Command(resume="Применить выбранные: 1, 5"))

    assert nodes == ["ask_user", "apply_change", "confirm"]
    pending = again.interrupts[0].value
    assert pending["question"].startswith("В черновике правки с номерами 1–2.")
    assert [c.status for c in changes(graph, deps)] == ["draft"]


def test_selection_that_breaks_a_rule_is_explained(monkeypatch) -> None:
    """Выбранные правки без остальных дают новое нарушение: причина и тот же черновик."""
    from edu_doc_agent.orchestration import generation
    from edu_doc_agent.orchestration.draft import DraftReview

    graph, deps, _, _ = selection_draft()

    async def broken(*args, **kwargs) -> DraftReview:
        return DraftReview([], ["появится нарушение «Итог таблицы» (Физика): 4 ≠ 5"], [])

    monkeypatch.setattr(generation, "review_draft", broken)
    again, nodes = run(graph, Command(resume="Применить выбранные: 2"))

    assert nodes == ["ask_user", "apply_change", "confirm"]
    assert (
        again.interrupts[0]
        .value["question"]
        .startswith(
            "Выбранные правки нельзя внести без остальных: появится нарушение «Итог таблицы»"
        )
    )
    assert [c.status for c in changes(graph, deps)] == ["draft"]
    assert document(deps).data.title == "Физика"


def test_applied_change_reports_what_remains_once() -> None:
    """Оставшееся замечание после проверки — в «Не исправлено»; без проверки — здесь."""
    from edu_doc_agent.orchestration.report import change_report
    from edu_doc_agent.orchestration.stores import Change

    change = Change(
        id="c1",
        session_id="s1",
        run_id="r1",
        goal="",
        edits=[ChangeEdit(document_id="d1", path="credits", old=8, new=6)],
        consequences=["останется замечание «Компетенции совпадают» (Физика)"],
        status="applied",
    )

    assert "Компетенции совпадают" not in change_report(change, {}, after_check=True)
    assert "- осталось замечание «Компетенции совпадают» (Физика)" in change_report(change, {})


def test_selection_is_applied_once_when_the_step_is_repeated() -> None:
    """Повтор шага после сбоя: черновик из того же выбора уже применён — он и возвращается,
    без новой проверки и перезаписи статуса (иначе правки внеслись бы второй раз)."""
    from edu_doc_agent.orchestration.generation import keep_groups

    graph, deps, _, _ = selection_draft()
    draft = next(c for c in changes(graph, deps) if c.status == "draft")
    run(graph, Command(resume="Применить выбранные: 1"))
    applied = next(c for c in changes(graph, deps) if c.status == "applied")

    again, problems = asyncio.run(keep_groups(deps, "s1", "r2", "02.03.02", draft, {1}))

    assert problems == [] and again is not None
    assert (again.id, again.status) == (applied.id, "applied")
    assert document(deps).data.credits == 4


def test_drop_edits_numbers_are_groups(monkeypatch) -> None:
    """Генератор убирает правку по номеру из текста черновика: группа — со связанными."""
    from edu_doc_agent.orchestration import generation
    from edu_doc_agent.orchestration.generation import DropEdits, _drop
    from edu_doc_agent.orchestration.stores import Change

    edit = lambda path, old, new: ChangeEdit(  # noqa: E731
        document_id="d1", path=path, old=old, new=new
    )
    draft = Change(
        id="c1",
        session_id="s1",
        run_id="r1",
        goal="",
        edits=[
            edit("credits", 8, 6),
            edit("competences/0/code", "УК-12", "УК-1"),
            edit("indicators/0/competence_code", "УК-12", "УК-1"),
        ],
    )
    seen = {}

    async def fake(deps, session_id, run_id, rules, documents, draft, dropped, reason):
        seen.update(dropped=dropped, reason=reason)
        return [], {}

    monkeypatch.setattr(generation, "drop_edits", fake)
    asyncio.run(_drop(None, "s1", "r1", [], [], draft, DropEdits(numbers=[2], reason="код")))

    assert seen == {"dropped": {1, 2}, "reason": "Без правок 2: код"}
    problems, _ = asyncio.run(
        _drop(None, "s1", "r1", [], [], draft, DropEdits(numbers=[3], reason="код"))
    )
    assert problems == ["в черновике правки с номерами 1–2"]
