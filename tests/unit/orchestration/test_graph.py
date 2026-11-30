"""Граф оркестрации: маршрутизация, оркестратор-агент, пауза и возобновление, код
направления, сброс запуска, повтор после сбоя.

LLM подменяется `FakeChatModel` по ролям агентов, состояние хранит `InMemorySaver`.
"""

import asyncio

import pytest
from graph_helpers import (
    Ingestor,
    Models,
    ask,
    call,
    config,
    decision,
    inputs,
    make_graph,
    rpd,
    run,
)
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from edu_doc_agent.orchestration import history as history_module
from edu_doc_agent.orchestration import make_input
from edu_doc_agent.orchestration.agent import AgentLimitError
from edu_doc_agent.orchestration.orchestrator import unknown_courses
from edu_doc_agent.orchestration.structured import MAX_SCHEMA_RETRIES
from edu_doc_agent.validation.findings import Finding

RPD_FILES = {"a.md": ("rpd", rpd(title="Физика"))}


def test_question_goes_to_qa_agent() -> None:
    models = Models(
        orchestrator=[decision(kind="question")],
        qa=[call("QAAnswer", answer="Ответ Q&A-агента")],
    )
    graph, _ = make_graph(models)

    state, nodes = run(graph, make_input("r1", "что такое УК-1?"))

    assert nodes == ["start", "orchestrator", "qa", "remember"]
    assert state.values["reply"] == "Ответ Q&A-агента"
    assert state.next == ()


def test_check_route_and_reporter() -> None:
    models = Models(
        orchestrator=[decision(kind="check")],
        reporter=[call("ReporterAnswer", message="Коротко о проверке.")],
    )
    graph, _ = make_graph(models, RPD_FILES)

    state, nodes = run(graph, make_input("r1", "проверь", files=inputs("a.md")))

    assert nodes == ["start", "ingest", "orchestrator", "check", "reporter", "remember"]
    assert state.values["direction_code"] == "02.03.02"
    reply = state.values["reply"]
    assert reply.startswith("Коротко о проверке.\n\nПроверка завершена.")
    # репортер видит только протокол: на вопросы пользователя отвечает Q&A-агент
    (reporter_input,) = models.calls("reporter")[0][1:]
    assert reporter_input.content.startswith("Проверка завершена.")
    assert "проверь" not in reporter_input.content


def test_check_and_fix_without_fixable_findings() -> None:
    graph, _ = make_graph(Models(orchestrator=[decision(kind="check_and_fix")]), RPD_FILES)

    state, nodes = run(graph, make_input("r1", "проверь и исправь", files=inputs("a.md")))

    assert nodes[-4:] == ["check", "generate", "reporter", "remember"]
    assert "Изменений нет" in state.values["reply"]


def test_action_routes_without_llm() -> None:
    models = Models()
    graph, _ = make_graph(models, RPD_FILES)

    state, nodes = run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    assert nodes == ["start", "ingest", "orchestrator", "check", "reporter", "remember"]
    assert state.values["kind"] == "check"
    assert models.calls("orchestrator") == []


def test_orchestrator_reads_findings_with_tools() -> None:
    """Оркестратор находит ID замечаний инструментом и передаёт их в Scope."""
    fid = "cross-check-rpd-credits-vs-workload-table:doc:a.md"
    models = Models(
        orchestrator=[
            call("get_findings", course_id="doc:a.md"),
            decision(kind="change", scope={"finding_ids": [fid]}),
        ],
        generator=[ask("Сколько з.е. оставить?")],
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(title="Физика", credits=6))})
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    state, nodes = run(graph, make_input("r2", "исправь трудоёмкость физики"))

    assert state.values["scope"]["finding_ids"] == [fid]
    tool_reply = models.calls("orchestrator")[1][-1]
    assert isinstance(tool_reply, ToolMessage)
    assert fid in tool_reply.content
    # генератор спросил пользователя: граф на паузе
    assert nodes[-2:] == ["orchestrator", "generate"]
    assert state.next == ("ask_user",)
    assert state.interrupts[0].value["type"] == "missing_data"


def test_scope_from_decision() -> None:
    scope = {"courses": ["Физика"], "rule_sets": ["cross_check"]}
    graph, _ = make_graph(Models(orchestrator=[decision(kind="check", scope=scope)]), RPD_FILES)

    state, _ = run(graph, make_input("r1", "сверь физику", files=inputs("a.md")))

    assert state.values["scope"] == {
        "courses": ["Физика"],
        "rule_sets": ["cross_check"],
        "finding_ids": [],
        "change_goal": None,
    }
    assert "ФГОС" not in state.values["reply"]


def test_clarification_pauses_and_resumes() -> None:
    unclear = decision(
        kind="unclear", question="Какие дисциплины проверить?", options=["Все", "Только физику"]
    )
    models = Models(orchestrator=[unclear, decision(kind="check")])
    graph, _ = make_graph(models, RPD_FILES)

    paused, nodes = run(graph, make_input("r1", "проверь", files=inputs("a.md")))

    assert nodes == ["start", "ingest", "orchestrator"]
    assert paused.next == ("ask_user",)
    assert paused.interrupts[0].value == {
        "type": "clarification",
        "question": "Какие дисциплины проверить?",
        "options": ["Все", "Только физику"],
        "change_id": None,
    }

    done, nodes = run(graph, Command(resume="все, кроме практики"))

    assert nodes == ["ask_user", "orchestrator", "check", "reporter", "remember"]
    # оркестратор решает заново по диалогу: в нём его вопрос и ответ пользователя
    second = models.calls("orchestrator")[1]
    assert [(type(m).__name__, m.content) for m in second[-2:]] == [
        ("AIMessage", "Какие дисциплины проверить?\nВарианты: Все; Только физику"),
        ("HumanMessage", "все, кроме практики"),
    ]
    dialog = [(type(m).__name__, m.content) for m in done.values["messages"]]
    assert dialog[0] == ("HumanMessage", "проверь")
    assert "Проверка завершена" in dialog[3][1]


def test_button_answer_is_marked_by_code() -> None:
    models = Models(
        orchestrator=[decision(kind="change", scope={"change_goal": "трудоёмкость"})],
        generator=[ask("Сколько з.е.?", ["6", "8"]), ask("Точно?", ["Да"])],
    )
    graph, _ = make_graph(models, RPD_FILES)
    run(graph, make_input("r1", "измени трудоёмкость", files=inputs("a.md")))

    run(graph, Command(resume="6"))

    # ответ — результат вызова ask_user того же агента; кнопку отмечает код
    reply = models.calls("generator")[1][-1]
    assert isinstance(reply, ToolMessage) and reply.name == "ask_user"
    assert reply.artifact == {"answer": "6", "option": True}
    assert "выбран вариант): 6" in reply.content
    assert len(models.calls("generator")) == 2  # первый вызов не повторяется


def test_question_comment_is_shown_before_question() -> None:
    models = Models(
        orchestrator=[decision(kind="change", scope={"change_goal": "трудоёмкость"})],
        generator=[
            ask("Сколько з.е.?", ["6", "8"]),
            ask("Сколько з.е.?", ["6", "8"], comment="В таблице итог 6, в тексте 8."),
        ],
    )
    graph, _ = make_graph(models, RPD_FILES)
    run(graph, make_input("r1", "измени трудоёмкость", files=inputs("a.md")))

    again, _ = run(graph, Command(resume="а почему спрашиваете?"))

    assert again.interrupts[0].value["question"] == "В таблице итог 6, в тексте 8.\n\nСколько з.е.?"


@pytest.mark.parametrize(
    ("answer", "choice", "code", "fgos_checked"),
    [
        ("02.03.02", {"direction_code": "02.03.02"}, "02.03.02", True),
        ("не надо ФГОС", {"skip_fgos": True}, "", False),
    ],
)
def test_asks_direction_code_when_missing(
    answer: str, choice: dict, code: str, fgos_checked: bool
) -> None:
    models = Models(
        orchestrator=[
            decision(kind="unclear", question="Укажите код направления.", options=["02.03.02"]),
            decision(kind="check", **choice),
        ]
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(direction_code=None))})

    paused, nodes = run(graph, make_input("r1", "проверь", files=inputs("a.md")))

    assert nodes[-1] == "orchestrator"
    assert paused.interrupts[0].value["type"] == "clarification"
    note = models.calls("orchestrator")[0][0].content  # системный промпт
    assert "Код направления в документах не найден; правила ФГОС есть для: 02.03.02." in note

    done, nodes = run(graph, Command(resume=answer))

    assert nodes == ["ask_user", "orchestrator", "check", "reporter", "remember"]
    assert models.calls("orchestrator")[1][-1].content == answer  # ответ — реплика диалога
    assert done.values["direction_code"] == code
    reply = done.values["reply"]
    assert ("Правила ФГОС не применялись" in reply) is not fgos_checked


def test_check_without_code_is_refused_until_asked() -> None:
    models = Models(
        orchestrator=[
            decision(kind="check"),  # кода нет ни в документах, ни в итоге
            decision(
                kind="unclear",
                question="Укажите код направления.",
                options=["02.03.02"],  # коды кнопками не показываются
                about="direction_code",
            ),
        ]
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(direction_code=None))})

    paused, _ = run(graph, make_input("r1", "проверь", files=inputs("a.md")))

    refused = models.calls("orchestrator")[1][-1]
    assert isinstance(refused, ToolMessage)
    assert "нужен код направления: правила ФГОС в каталоге есть для 02.03.02" in refused.content
    assert paused.interrupts[0].value["options"] == ["Проверить без ФГОС"]


def test_entered_direction_code_must_have_rules() -> None:
    models = Models(
        orchestrator=[
            decision(kind="unclear", question="Укажите код направления."),
            decision(kind="check", direction_code="03.03.02"),  # опечатка: правил для кода нет
            decision(kind="unclear", question="Для 03.03.02 правил нет.", options=["02.03.02"]),
            decision(kind="check", direction_code="02.03.02"),
        ]
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(direction_code=None))})
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    again, _ = run(graph, Command(resume="03.03.02"))

    refused = models.calls("orchestrator")[2][-1]
    assert isinstance(refused, ToolMessage)
    # код пользователя без правил: другое направление вместо него не предлагается
    assert "для направления 03.03.02 правил ФГОС в каталоге нет" in refused.content
    assert "Не предлагай вместо него другое направление" in refused.content
    assert again.interrupts[0].value["options"] == ["02.03.02"]
    done, _ = run(graph, Command(resume="02.03.02"))
    assert done.values["direction_code"] == "02.03.02"
    assert "Правила ФГОС не применялись" not in done.values["reply"]


def test_ingest_only_with_files() -> None:
    ingestor = Ingestor(RPD_FILES)
    graph, _ = make_graph(Models(qa=[call("QAAnswer", answer="ok")]), ingestor=ingestor)

    _, nodes = run(graph, make_input("r1", "?", action="qa"))
    assert "ingest" not in nodes

    run(graph, make_input("r2", "проверь", action="check", files=inputs("a.md")))
    assert ingestor.paths == ["a.md"]


def test_document_snapshot_removes_deleted_and_preserves_other_sessions() -> None:
    models = Models(qa=[call("QAAnswer", answer="ok")] * 5)
    graph, deps = make_graph(models, RPD_FILES)
    run(graph, make_input("r1", "?", action="qa", files=inputs("a.md")), session="s1")
    run(graph, make_input("r2", "?", action="qa", files=inputs("a.md")), session="s2")
    finding = Finding(
        id="rule:doc:a.md",
        session_id="s1",
        run_id="r1",
        rule_id="rule",
        rule_title="Rule",
        rule_set="spbu",
        severity="warning",
        fixable=False,
        document_id="doc:a.md",
        course=None,
        status="violation",
        message="test",
    )
    asyncio.run(deps.stores.save_findings("s1", [finding]))
    asyncio.run(graph.aupdate_state(config("s1"), {"finding_ids": [finding.id]}))

    kept, _ = run(graph, make_input("r3", "?", action="qa"), session="s1")
    assert kept.values["document_ids"] == ["doc:a.md"]
    removed, _ = run(
        graph, make_input("r4", "?", action="qa", files=[], files_are_snapshot=True), session="s1"
    )
    assert removed.values["document_ids"] == []
    assert removed.values["finding_ids"] == []
    assert asyncio.run(deps.stores.list_documents("s1")) == []
    assert asyncio.run(deps.stores.get_findings("s1", [finding.id])) == []
    other, _ = run(graph, make_input("r5", "?", action="qa"), session="s2")
    assert other.values["document_ids"] == ["doc:a.md"]


def test_removing_latest_version_restores_previous_version() -> None:
    docs = {"old": ("rpd", rpd(title="Старая")), "new": ("rpd", rpd(title="Новая"))}
    graph, deps = make_graph(Models(qa=[call("QAAnswer", answer="ok")] * 3), docs)
    old = {"document_id": "old-id", "storage_key": "old", "filename": "a.md"}
    new = {"document_id": "new-id", "storage_key": "new", "filename": "a.md"}
    run(graph, make_input("r1", "?", action="qa", files=[old, new]))
    documents = asyncio.run(deps.stores.list_documents("s1"))
    assert [d.document_id for d in documents] == ["new-id"]

    state, _ = run(graph, make_input("r2", "?", action="qa", files=[old], files_are_snapshot=True))
    assert state.values["document_ids"] == ["old-id"]
    documents = asyncio.run(deps.stores.list_documents("s1"))
    assert [d.document_id for d in documents] == ["old-id"]


def test_unknown_document_is_reported() -> None:
    class Failing(Ingestor):
        async def ingest(self, session_id, file):
            raise ValueError(f"{file['filename']}: не удалось определить тип документа по титулу")

    graph, _ = make_graph(Models(), ingestor=Failing({}))

    state, _ = run(graph, make_input("r1", "проверь", action="check", files=inputs("x.docx")))

    assert "x.docx: не удалось определить тип документа" in state.values["reply"]


def test_run_fields_reset_and_session_data_kept() -> None:
    models = Models(
        orchestrator=[decision(kind="check"), decision(kind="question")],
        qa=[call("QAAnswer", answer="ответ")],
    )
    graph, _ = make_graph(models, RPD_FILES)
    first, _ = run(graph, make_input("r1", "проверь", files=inputs("a.md")))

    second, nodes = run(graph, make_input("r2", "вопрос"))

    assert "ingest" not in nodes
    assert second.values["check_summary"] is None
    assert second.values["document_ids"] == ["doc:a.md"]
    assert second.values["finding_ids"] == first.values["finding_ids"]
    assert second.values["direction_code"] == "02.03.02"


def test_action_not_inherited_by_next_run() -> None:
    models = Models(orchestrator=[decision(kind="question")], qa=[call("QAAnswer", answer="ok")])
    graph, _ = make_graph(models, RPD_FILES)
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    state, _ = run(graph, make_input("r2", "вопрос"))

    assert state.values["kind"] == "question"
    assert len(models.calls("orchestrator")) == 1


def test_retry_after_failure_continues_from_last_step() -> None:
    ingestor = Ingestor(RPD_FILES, fail_times=1)
    graph, _ = make_graph(Models(), ingestor=ingestor)

    with pytest.raises(RuntimeError, match="сбой извлечения"):
        run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))
    failed = asyncio.run(graph.aget_state(config()))
    assert failed.next == ("ingest",)
    assert not failed.interrupts

    state, nodes = run(graph, None)

    assert nodes[0] == "ingest"
    assert state.values["reply"]
    assert ingestor.paths == ["a.md", "a.md"]


def test_sessions_are_isolated() -> None:
    graph, _ = make_graph(Models(), RPD_FILES)
    run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")), session="s1")

    state, _ = run(graph, make_input("r1", "проверь", action="check"), session="s2")

    assert state.values["document_ids"] == []
    assert "Нет загруженных документов" in state.values["reply"]


def test_invalid_decision_is_retried_with_error() -> None:
    models = Models(orchestrator=[decision(scope={}), decision(kind="check")])
    graph, _ = make_graph(models, RPD_FILES)

    state, _ = run(graph, make_input("r1", "проверь", files=inputs("a.md")))

    assert state.values["kind"] == "check"
    retry = models.calls("orchestrator")[1][-1]
    assert isinstance(retry, ToolMessage)
    assert "ответ не соответствует схеме" in retry.content and "kind" in retry.content


def test_invalid_decision_gives_up() -> None:
    bad = [decision(scope={}) for _ in range(MAX_SCHEMA_RETRIES + 1)]
    graph, _ = make_graph(Models(orchestrator=bad))

    with pytest.raises(AgentLimitError):
        run(graph, make_input("r1", "проверь"))


def test_scope_passed_as_json_string_is_decoded() -> None:
    scope = '{"courses": ["Физика"], "rule_sets": ["cross_check"]}'
    graph, _ = make_graph(Models(orchestrator=[decision(kind="check", scope=scope)]), RPD_FILES)

    state, _ = run(graph, make_input("r1", "сверь физику", files=inputs("a.md")))

    assert state.values["scope"]["courses"] == ["Физика"]


def test_scope_courses_must_be_session_documents() -> None:
    """Код не читает запрос: он проверяет итог оркестратора по загруженным документам."""
    name = "Программирование и информационные технологии"
    models = Models(
        orchestrator=[
            decision(kind="question", scope={"courses": [name]}),  # программа — не дисциплина
            decision(kind="question", scope={"missing_courses": [name]}),  # и не «нет в документах»
        ],
        qa=[call("QAAnswer", answer="ok")],
    )
    graph, _ = make_graph(models, RPD_FILES)

    state, _ = run(graph, make_input("r1", "что в программе?", files=inputs("a.md")))

    refused = models.calls("orchestrator")[1][-1]
    assert "среди документов нет дисциплин: Программирование и информационные" in (refused.content)
    assert "Загружены: «Физика»" in refused.content
    # дисциплину, которую пользователь не называл, код убирает из объёма сам
    assert len(models.calls("orchestrator")) == 2
    assert state.values["scope"]["courses"] == []


def test_named_course_missing_from_documents_is_asked_again() -> None:
    models = Models(
        orchestrator=[
            decision(kind="question", scope={"courses": ["Химия"]}),
            decision(kind="question", scope={"missing_courses": ["Химия"]}),
        ],
        qa=[call("QAAnswer", answer="ok")],
    )
    graph, _ = make_graph(models, RPD_FILES)

    state, _ = run(graph, make_input("r1", "что в РПД по химии?", files=inputs("a.md")))

    refused = models.calls("orchestrator")[1][-1]
    assert "среди документов нет дисциплин: Химия" in refused.content
    assert "Загружены: «Физика»" in refused.content
    assert state.values["scope"]["courses"] == ["Химия"]


def test_unknown_courses() -> None:
    titles = ["Физика", "Машинное обучение"]

    assert unknown_courses(["машинное обучение", "Физика", "Химия"], titles) == ["Химия"]


# --- диалог сессии ---------------------------------------------------------------------------


def test_follow_up_sees_previous_turns() -> None:
    models = Models(
        orchestrator=[decision(kind="question"), decision(kind="question")],
        qa=[
            call("QAAnswer", answer="Уточните код направления программы."),
            call("QAAnswer", answer="Для 02.04.02 объём — 120 з.е."),
        ],
    )
    graph, _ = make_graph(models)
    run(graph, make_input("r1", "какие курсы в магистратуре ИИ?"))

    state, _ = run(graph, make_input("r2", "02.04.02"))

    # агенты получают диалог сообщениями, последнее — новый запрос
    qa = [(type(m).__name__, m.content) for m in models.calls("qa")[1][1:]]
    assert qa == [
        ("HumanMessage", "какие курсы в магистратуре ИИ?"),
        ("AIMessage", "Уточните код направления программы."),
        ("HumanMessage", "02.04.02"),
    ]
    assert [m.content for m in models.calls("orchestrator")[1][1:]] == [
        "какие курсы в магистратуре ИИ?",
        "Уточните код направления программы.",
        "02.04.02",
    ]
    assert state.values["messages"][-1].content == "Для 02.04.02 объём — 120 з.е."


def test_long_history_is_summarized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history_module, "HISTORY_CHARS", 60)
    monkeypatch.setattr(history_module, "KEEP_MESSAGES", 2)
    models = Models(
        orchestrator=[decision(kind="question") for _ in range(3)],
        qa=[call("QAAnswer", answer=f"ответ {i} " + "x" * 20) for i in range(3)],
        summarizer=[
            call("Summary", summary="Спрашивали о вопросе 1."),
            call("Summary", summary="Спрашивали о вопросах 1 и 2."),
        ],
    )
    graph, _ = make_graph(models)
    run(graph, make_input("r1", "вопрос 1"))
    run(graph, make_input("r2", "вопрос 2"))

    state, _ = run(graph, make_input("r3", "вопрос 3"))

    assert state.values["summary"] == "Спрашивали о вопросах 1 и 2."
    # свёрнутые сообщения удалены из состояния (RemoveMessage)
    assert [m.content for m in state.values["messages"]] == ["вопрос 3", "ответ 2 " + "x" * 20]
    assert "Пользователь: вопрос 1" in models.calls("summarizer")[0][-1].content
    assert "Прежнее краткое содержание: Спрашивали о вопросе 1." in (
        models.calls("summarizer")[1][-1].content
    )
    # краткое содержание идёт агенту вместе с последними сообщениями
    request = [m.content for m in models.calls("qa")[2][1:]]
    assert request == [
        "Краткое содержание более раннего диалога: Спрашивали о вопросе 1.",
        "вопрос 2",
        "ответ 1 " + "x" * 20,
        "вопрос 3",
    ]


def test_empty_session_answers_without_session_tools() -> None:
    models = Models(
        qa=[call("find_course", query="программа"), call("QAAnswer", answer="Нет документов.")]
    )
    graph, _ = make_graph(models)

    run(graph, make_input("r1", "какие курсы в программе?", action="qa"))

    system = models.calls("qa")[0][0].content
    assert "Документы сессии: не загружено ни одного документа." in system
    tool_reply = models.calls("qa")[1][-1]
    assert (
        isinstance(tool_reply, ToolMessage) and "Нет инструмента find_course" in tool_reply.content
    )


def test_document_code_without_rules_is_reported() -> None:
    graph, _ = make_graph(Models(), {"a.md": ("rpd", rpd(direction_code="09.03.04"))})

    state, _ = run(graph, make_input("r1", "проверь", action="check", files=inputs("a.md")))

    reply = state.values["reply"]
    assert "Правила ФГОС не применялись: для направления 09.03.04 их нет в каталоге." in reply
    assert "Итог: проверка неполная." in reply or "Итог: есть нарушения." in reply


def test_code_not_named_by_user_is_refused() -> None:
    models = Models(
        orchestrator=[
            decision(kind="check", direction_code="02.03.02"),  # единственный код каталога
            decision(kind="unclear", question="Укажите код направления.", options=["02.03.02"]),
            decision(kind="check", direction_code="02.03.02"),
        ]
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(direction_code=None))})

    paused, _ = run(graph, make_input("r1", "проверь", files=inputs("a.md")))

    refused = models.calls("orchestrator")[1][-1]
    assert "кода 02.03.02 нет ни в документах, ни в репликах пользователя" in refused.content
    done, _ = run(graph, Command(resume="02.03.02"))  # код назвал пользователь
    assert done.values["direction_code"] == "02.03.02"


def test_orchestrator_has_no_ask_user() -> None:
    models = Models(
        orchestrator=[ask("Что именно вас интересует?", ["Зачёты"]), decision(kind="question")],
        qa=[call("QAAnswer", answer="Документов нет.")],
    )
    graph, _ = make_graph(models)

    state, nodes = run(graph, make_input("r1", "сколько зачётов по физике?"))

    refused = models.calls("orchestrator")[1][-1]
    assert isinstance(refused, ToolMessage) and "Нет инструмента ask_user" in refused.content
    assert nodes[-2:] == ["qa", "remember"]


def test_unclear_kind_is_asked_and_decided_again() -> None:
    unclear = decision(kind="unclear", question="Проверить или исправить?", options=["Проверить"])
    models = Models(orchestrator=[unclear, decision(kind="check")])
    graph, _ = make_graph(models, RPD_FILES)

    paused, _ = run(graph, make_input("r1", "сделай с физикой", files=inputs("a.md")))

    assert paused.interrupts[0].value["question"] == "Проверить или исправить?"
    done, nodes = run(graph, Command(resume="Проверить"))
    assert nodes == ["ask_user", "orchestrator", "check", "reporter", "remember"]
    # ответ пришёл в диалог: оркестратор решает заново по нему
    assert models.calls("orchestrator")[1][-1].content == "Проверить"


def test_declined_fgos_for_code_without_rules_is_reported() -> None:
    models = Models(
        orchestrator=[
            decision(kind="unclear", question="Укажите код направления.", options=["02.03.02"]),
            decision(kind="unclear", question="Для 03.03.02 правил нет. Без ФГОС?"),
            # «без ФГОС»: код пользователя сохраняется, наборы правил сузила модель
            decision(
                kind="check",
                scope={"rule_sets": ["spbu", "cross_check"]},
                skip_fgos=True,
                direction_code="03.03.02",
            ),
        ]
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(direction_code=None))})
    run(graph, make_input("r1", "проверь", files=inputs("a.md")))
    run(graph, Command(resume="03.03.02"))

    done, _ = run(graph, Command(resume="Без ФГОС"))

    assert done.values["direction_code"] == "03.03.02"
    reply = done.values["reply"]
    assert "Правила ФГОС не применялись: для направления 03.03.02 их нет в каталоге." in reply


def test_declined_fgos_without_code_is_reported() -> None:
    models = Models(
        orchestrator=[
            decision(kind="unclear", question="Укажите код направления.", options=["02.03.02"]),
            decision(kind="check", skip_fgos=True),
        ]
    )
    graph, _ = make_graph(models, {"a.md": ("rpd", rpd(direction_code=None))})
    run(graph, make_input("r1", "проверь", files=inputs("a.md")))

    done, _ = run(graph, Command(resume="не надо ФГОС"))

    assert done.values["direction_code"] == ""
    assert "проверка по ФГОС отменена пользователем" in done.values["reply"]


def test_declined_fgos_wins_over_the_document_code() -> None:
    models = Models(orchestrator=[decision(kind="check", skip_fgos=True)])
    graph, _ = make_graph(models, RPD_FILES)  # в РПД единственный код 02.03.02

    done, _ = run(graph, make_input("r1", "проверь без ФГОС", files=inputs("a.md")))

    assert done.values["direction_code"] == ""
    assert done.values["check_summary"]["direction_code"] == ""
    assert not any(i.startswith("fgos-") for i in done.values["finding_ids"])
    assert "проверка по ФГОС отменена пользователем" in done.values["reply"]

    # интерфейс задал проверку: модель не вызывается, отказ сессии сохраняется
    again, _ = run(graph, make_input("r2", "проверь", action="check"))

    assert again.values["direction_code"] == ""
    assert "проверка по ФГОС отменена пользователем" in again.values["reply"]


def test_new_version_of_a_file_replaces_the_document() -> None:
    files = {
        "v1.md": ("rpd", rpd(title="Физика", credits=8)),
        "v2.md": ("rpd", rpd(title="Физика")),
    }
    graph, deps = make_graph(Models(), files)
    old = {"document_id": "d-old", "storage_key": "v1.md", "filename": "РПД.md"}
    new = {"document_id": "d-new", "storage_key": "v2.md", "filename": "РПД.md"}
    first, _ = run(graph, make_input("r1", "проверь", action="check", files=[old]))
    assert any(i.endswith(":d-old") for i in first.values["finding_ids"])

    second, _ = run(graph, make_input("r2", "проверь", action="check", files=[old, new]))

    assert second.values["document_ids"] == ["d-new"]
    assert not any(i.endswith(":d-old") for i in second.values["finding_ids"])
    stored = asyncio.run(deps.stores.list_documents("s1"))
    assert [d.document_id for d in stored] == ["d-new"]


def test_course_scope_needs_a_course_named_by_the_user() -> None:
    models = Models(
        orchestrator=[
            decision(kind="check", scope={"courses": ["Физика"]}),  # объём не просили
            decision(kind="check"),
        ]
    )
    graph, _ = make_graph(models, RPD_FILES)

    state, _ = run(graph, make_input("r1", "проверь документы", files=inputs("a.md")))

    assert len(models.calls("orchestrator")) == 1  # объём исправлен кодом
    assert state.values["scope"]["courses"] == []


@pytest.mark.parametrize("request_text", ["сверь документы с ФГОС", "только проверь, без правок"])
def test_check_and_fix_needs_an_explicit_request_to_fix(request_text: str) -> None:
    models = Models(orchestrator=[decision(kind="check_and_fix"), decision(kind="check")])
    graph, _ = make_graph(models, RPD_FILES)

    state, _ = run(graph, make_input("r1", request_text, files=inputs("a.md")))

    refused = models.calls("orchestrator")[1][-1]
    assert "пользователь не просил исправлять" in refused.content
    assert state.values["kind"] == "check"


def test_one_word_of_the_title_names_the_course() -> None:
    files = {"a.md": ("rpd", rpd(title="Архитектура вычислительных систем"))}
    scope = {"courses": ["Архитектура вычислительных систем"]}
    graph, _ = make_graph(Models(orchestrator=[decision(kind="check", scope=scope)]), files)

    state, _ = run(graph, make_input("r1", "проверь РПД по архитектуре", files=inputs("a.md")))

    assert state.values["scope"]["courses"] == ["Архитектура вычислительных систем"]


def test_broken_file_is_reported_once_and_the_session_keeps_working() -> None:
    from edu_doc_agent.orchestration.ingest import UnknownDocumentError

    class Broken(Ingestor):
        async def ingest(self, session_id, file):
            if file["filename"] == "broken.docx":
                raise UnknownDocumentError("broken.docx: файл повреждён или не читается")
            return await super().ingest(session_id, file)

    models = Models(orchestrator=[decision(kind="check"), decision(kind="check")])
    ingestor = Broken(RPD_FILES)
    graph, _ = make_graph(models, ingestor=ingestor)
    files = inputs("a.md", "broken.docx")

    first, _ = run(graph, make_input("r1", "проверь", action="check", files=files))
    second, _ = run(graph, make_input("r2", "проверь", action="check", files=files))

    assert "broken.docx: файл повреждён" in first.values["reply"]
    assert "broken.docx" not in second.values["reply"]  # битый файл не разбирается заново
    assert second.values["document_ids"] == ["doc:a.md"]


def test_declined_fgos_is_not_a_missing_code_and_old_fgos_findings_go() -> None:
    from edu_doc_agent.orchestration.check import _fgos_not_checked

    models = Models(orchestrator=[decision(kind="check", skip_fgos=True)])
    graph, deps = make_graph(models, RPD_FILES)
    # прежний запуск проверил программу без кода: «не указан код» и замечание ФГОС
    stale = ["fgos:program", "fgos-02.03.02-uk-codes:doc:a.md"]
    asyncio.run(deps.stores.save_findings("s1", [_fgos_not_checked("s1", "r0")]))
    asyncio.run(graph.aupdate_state(config(), {"finding_ids": stale}))

    declined, _ = run(graph, make_input("r1", "проверь без ФГОС", files=inputs("a.md")))

    reply = declined.values["reply"]
    assert "проверка по ФГОС отменена пользователем" in reply
    assert "не указан код направления" not in reply
    assert not set(stale) & set(declined.values["finding_ids"])
