"""Синтетический чат с настоящим BaseChatModel.astream и контрольными точками LangGraph."""

import asyncio
import json
from typing import Any
from uuid import UUID

import httpx
import openai
import pytest
from graph_helpers import (
    Models,
    answer_id,
    ask,
    call,
    config,
    decision,
    inputs,
    make_graph,
    plan,
    rpd,
)
from langchain_core.messages import AIMessageChunk, ToolMessage
from langchain_core.outputs import ChatGenerationChunk

from edu_doc_agent.config import Settings
from edu_doc_agent.llm import FakeChatModel, get_chat_model
from edu_doc_agent.orchestration import structured
from edu_doc_agent.orchestration.composition import ProseGuard
from edu_doc_agent.orchestration.report import report_reply
from edu_doc_agent.orchestration.session import run_turn
from edu_doc_agent.orchestration.streaming import TurnStream, current_stream

CLAIM = "Объём не менее 20 з.е. (ФГОС 02.03.02, п. 2.1)."
FILES = {"a.md": ("rpd", rpd(title="Физика", credits=6))}
ERROR = AIMessageChunk(content="", response_metadata={"finish_reason": "error"})


class Chat(FakeChatModel):
    """Закрытые вызовы через ainvoke, независимые сценарии публичной генерации."""

    scripts: list[list[Any]] = []
    requests: list[list[Any]] = []

    async def _astream(self, messages, **kwargs):
        self.requests.append(list(messages))
        for item in self.scripts.pop(0):
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, asyncio.Event):
                await item.wait()
                continue
            if not isinstance(item, AIMessageChunk):
                item = AIMessageChunk(content=item)
            yield ChatGenerationChunk(message=item)


class Events(list):
    async def __call__(self, event):
        self.append(event)

    @property
    def starts(self):
        return [e for e in self if e.type == "message_start"]

    @property
    def tokens(self):
        return [e.delta for e in self if e.type == "token"]

    def check(self, kind, text, attempts=1):
        assert len(self.starts) == len({UUID(s.message_id) for s in self.starts}) == attempts
        assert all(s.kind == kind for s in self.starts)
        active = None
        result = ""
        for event in self:
            if event.type == "message_start":
                active = event.message_id
                result = ""
            elif event.type == "token":
                assert active == event.message_id
                assert event.delta and "\0" not in event.delta
                result += event.delta
            else:
                assert event.type == "stage"
        assert result == text


def graph_with(role, chat, **kwargs):
    models = Models()
    models.by_role[role] = chat
    return make_graph(models, FILES, **kwargs)[0]


def qa(*, private=None):
    return Chat(messages=iter(private or [call("QAAnswer", answer=CLAIM)]))


def reporter_chat(*scripts):
    return Chat(messages=iter([]), scripts=list(scripts))


@pytest.mark.parametrize(
    "embedded",
    [
        "<think>черновик</think>",
        "\n\n<ThI\x00nK>черновик",
        "черновик</think>",
        "<reasoning>черновик</reasoning>",
        "<tool_call>черновик</tool_call>",
        'ToolMessage(content="черновик")',
        "<|im_start|>assistant\nчерновик",
        "<|channel|>analysis<|message|>черновик",
        '{"tool_calls": [{"name": "черновик"}]}',
        '[\n  { "role" : "assistant", "content": "черновик" }\n]',
        '\n```JSON\n{"answer": "черновик"}\n```',
        '\n~~~ json\n["черновик"]\n~~~',
    ],
)
def test_embedded_service_output_never_reaches_public_model_or_history(embedded):
    candidate = f"Ответ готов. {embedded}"
    chat = qa(
        private=[call("QAAnswer", answer=candidate), call("QAAnswer", answer=CLAIM)],
    )
    events = Events()
    graph = graph_with("qa", chat)
    turn = asyncio.run(run_turn(graph, "s1", "r", "?", action="qa", on_event=events))
    state = asyncio.run(graph.aget_state(config()))
    expected = CLAIM
    assert (turn.reply, "".join(events.tokens), state.values["messages"][-1].content) == (
        expected,
        expected,
        expected,
    )
    events.check("qa", expected)
    assert len(chat.calls) == 2 and "служебный формат" in chat.calls[1][-1].content
    assert not chat.requests and events.tokens == [CLAIM]
    assert state.values["reply"] == expected


@pytest.mark.parametrize(
    "answer",
    [
        r"{x ∈ ℝ | x < 3} и $\frac{a^{2}}{b}$, где b > 0.",
        'Множество {"А", "Б"} и интервал [0, 1]. См. [1, с. 5].',
        "**Источник** — [ФГОС, п. 2.1](https://example.test/rules#p2).<br>См. также [2].",
        "Пример с `{n}` и JSON в названии курса\n\n```python\nvalues = {1, 2}\n```",
    ],
)
def test_ordinary_prose_preserves_braces_citations_and_markdown(answer):
    chat = qa(private=[call("QAAnswer", answer=answer)])
    graph = graph_with("qa", chat)
    events = Events()
    turn = asyncio.run(run_turn(graph, "s1", "r", "?", action="qa", on_event=events))
    events.check("qa", answer)
    assert len(chat.calls) == 1 and not chat.requests
    assert (
        turn.reply
        == asyncio.run(graph.aget_state(config())).values["messages"][-1].content
        == answer
    )


def test_rejected_prose_is_not_used_as_fallback():
    bad = call("QAAnswer", answer="Ответ готов. <think>черновик</think>")
    chat = qa(private=[bad] * (structured.MAX_SCHEMA_RETRIES + 1))
    graph = graph_with("qa", chat)
    events = Events()
    turn = asyncio.run(run_turn(graph, "s1", "r", "?", action="qa", on_event=events))
    assert not chat.requests
    assert "не прошёл проверку данных" in turn.reply
    assert "черновик" not in turn.reply
    events.check("error", turn.reply)
    assert asyncio.run(graph.aget_state(config())).values["messages"][-1].content == turn.reply


@pytest.mark.parametrize("stream", [True, False])
def test_service_output_in_generator_comment_or_quoted_draft_is_rejected(stream):
    bad = "Предлагаю текст. <think>черновик</think>"
    accepted = ask("Подходит?", draft="Множество {1, 2}.")
    chat = Chat(
        messages=iter(
            [
                ask("Вопрос?", comment=bad),
                ask("Вопрос?", draft=bad),
                ask('"role": "assistant"}', comment="Предлагаю {"),
                accepted,
            ]
        ),
    )
    graph = graph_with("generator", chat)
    events = Events()
    turn = asyncio.run(
        run_turn(
            graph,
            "s1",
            "r",
            "цель",
            action="generate",
            files=inputs("a.md"),
            on_event=events if stream else None,
        )
    )
    expected = "Подходит?\n\n«Множество {1, 2}.»"
    if stream:
        events.check("missing_data", expected)
    pending = asyncio.run(graph.aget_state(config())).values["pending"]
    assert pending["question"] == turn.question["question"] == expected
    assert pending["call_id"] == answer_id(accepted)
    assert len(chat.calls) == 4
    assert not chat.requests


def test_qa_publishes_only_accepted_answer_in_one_block_and_replays():
    chat = qa(
        private=[
            call("QAAnswer", answer="неверно: cr\0edits"),
            call("QAAnswer", answer="ещё не принято: doc:a.md"),
            call("QAAnswer", answer=" \0" + CLAIM + "  "),
        ]
    )
    graph = graph_with("qa", chat)
    events, replay = Events(), Events()
    turn = asyncio.run(
        run_turn(graph, "s1", "r", "?", action="qa", files=inputs("a.md"), on_event=events)
    )
    assert turn.reply == CLAIM
    events.check("qa", CLAIM)
    assert "credits" in chat.calls[1][-1].content
    state = asyncio.run(graph.aget_state(config()))
    assert [m.content for m in state.values["messages"]] == ["?", CLAIM]
    assert asyncio.run(run_turn(graph, "s1", "r", "?", on_event=replay)) == turn
    replay.check("qa", CLAIM)
    assert events.tokens == replay.tokens == [CLAIM] and replay.starts != events.starts
    assert len(chat.calls) == 3 and not chat.requests


@pytest.mark.parametrize("identifier", ["2", "3", "2026"])
def test_numeric_call_id_preserves_citations_and_quantities(identifier):
    answer = "См. ФГОС, п. 2.1. Объём — 2 зачётные единицы, раздел 3, 2026 год."
    accepted = call("QAAnswer", answer=answer)
    accepted.tool_calls[0]["id"] = identifier
    chat = qa(private=[accepted])
    events = Events()
    turn = asyncio.run(
        run_turn(graph_with("qa", chat), "s1", "r", "?", action="qa", on_event=events)
    )
    assert turn.reply == answer and events.tokens == [answer]
    assert len(chat.calls) == 1 and not chat.requests
    events.check("qa", answer)


@pytest.mark.parametrize(("identifier", "leak"), [("2", "tool_call_id=2"), ("call_7", "call_7")])
def test_qa_rejects_service_identifier(identifier, leak):
    rejected = call("QAAnswer", answer="Ответ " + leak)
    rejected.tool_calls[0]["id"] = identifier
    chat = qa(private=[rejected, call("QAAnswer", answer=CLAIM)])
    events = Events()
    turn = asyncio.run(
        run_turn(graph_with("qa", chat), "s1", "r", "?", action="qa", on_event=events)
    )
    assert len(chat.calls) == 2 and not chat.requests
    assert events.tokens == [turn.reply] == [CLAIM]


def test_no_callback_compatibility():
    chat = qa()
    turn = asyncio.run(run_turn(graph_with("qa", chat), "s1", "r", "?", action="qa"))
    assert turn.reply == CLAIM and not chat.requests and len(chat.calls) == 1


def failure(status):
    request = httpx.Request("POST", "https://example.test")
    error = {
        422: openai.UnprocessableEntityError,
        429: openai.RateLimitError,
        503: openai.InternalServerError,
    }[status]
    return error("служебная ошибка", response=httpx.Response(status, request=request), body=None)


@pytest.mark.parametrize(
    "interruption", [failure(422), failure(429), failure(503), ERROR, ConnectionError()]
)
def test_provider_restarts_whole_message(monkeypatch, interruption):
    monkeypatch.setattr(structured, "RETRY_DELAY", 0)
    events = Events()
    chat = reporter_chat(["Первый итог", interruption], ["Нарушения ", "обнаружены."])
    graph = graph_with("reporter", chat)
    turn = asyncio.run(
        run_turn(graph, "s1", "r", "?", action="check", files=inputs("a.md"), on_event=events)
    )
    assert len(chat.requests) == 2 and chat.requests[0] == chat.requests[1]
    assert turn.reply.startswith("Нарушения обнаружены.\n\nПроверка завершена.")
    events.check("report", turn.reply, attempts=2)
    assert events.tokens[0] == "Первый итог"
    state = asyncio.run(graph.aget_state(config()))
    assert "Первый итог" not in turn.reply
    assert state.values["messages"][-1].content == turn.reply


@pytest.mark.parametrize("error_type", ["server_error", "invalid_request_error"])
def test_openai_error_event_inside_successful_http_stream(monkeypatch, error_type):
    monkeypatch.setattr(structured, "RETRY_DELAY", 0)
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        first = len(requests) == 1
        delta = {
            "role": "assistant",
            "content": "Первый итог" if first else "Нарушений не обнаружено.",
        }
        chunk = {
            "id": "x",
            "object": "chat.completion.chunk",
            "model": "qwen3",
            "created": 0,
            "choices": [{"index": 0, "delta": delta, "finish_reason": None if first else "stop"}],
        }
        data = [chunk]
        if first:
            data.append({"error": {"type": error_type, "message": "synthetic failure"}})
        body = "".join(f"data: {json.dumps(item)}\n\n" for item in data) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    settings = Settings(
        _env_file=None, llm_base_url="https://llm.example/v1", llm_api_key="k", llm_model="qwen3"
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    model = get_chat_model("reporter", settings, http_async_client=client, max_retries=0)
    events = Events()
    protocol = "Итог: нарушений нет."
    result = render(model, events, protocol, [protocol])
    retry = error_type == "server_error"
    assert len(requests) == (2 if retry else 1)
    assert all(req["stream"] for req in requests)
    assert events.tokens[0] == "Первый итог"
    assert result == ("Нарушений не обнаружено.\n\n" if retry else "") + protocol
    events.check("report", result, attempts=2)


def test_private_failure_safe_error_and_replay(monkeypatch):
    monkeypatch.setattr(structured, "RETRY_DELAY", 0)
    bad = call("QAAnswer", answer="секрет")
    bad.response_metadata = {"finish_reason": "error"}
    chat = qa(private=[bad] * (structured.PROVIDER_RETRIES + 1))
    graph = graph_with("qa", chat)
    for _ in range(2):
        events = Events()
        turn = asyncio.run(run_turn(graph, "s1", "r", "?", action="qa", on_event=events))
        assert "временно недоступна" in turn.reply and "секрет" not in turn.reply
        events.check("error", turn.reply)
    assert not chat.requests


def test_cancel_between_chunks_has_no_fallback():
    events = Events()
    chat = reporter_chat(["Выявлены", " нарушения", " в РПД."])
    graph = graph_with("reporter", chat)

    async def cancel():
        if events.tokens:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            run_turn(
                graph,
                "s1",
                "r",
                "?",
                action="check",
                files=inputs("a.md"),
                on_event=events,
                check_cancel=cancel,
            )
        )
    assert events.tokens == ["Выявлены"] and len(chat.requests) == 1
    state = asyncio.run(graph.aget_state(config()))
    assert not state.values.get("reply")
    assert [m.content for m in state.values["messages"]] == ["?"]


def test_clarification_and_interrupt_replay():
    chat = Chat(
        messages=iter(
            [
                decision(kind="unclear", question="Какой код?", about="direction_code"),
                decision(kind="question"),
            ]
        ),
    )
    models = Models()
    models.by_role.update(orchestrator=chat, qa=qa())
    graph, _ = make_graph(models)
    first, saved, done = Events(), Events(), Events()
    paused = asyncio.run(run_turn(graph, "s1", "r", "?", on_event=first))
    first.check("clarification", paused.question["question"])
    assert first.tokens == [paused.question["question"]] == ["Какой код?"]
    assert not chat.requests and len(chat.calls) == 1
    assert paused.question["options"] == ["Проверить без ФГОС"]
    assert asyncio.run(run_turn(graph, "s1", "r", "?", on_event=saved)) == paused
    assert saved.tokens == [paused.question["question"]]
    saved.check("clarification", paused.question["question"])
    assert saved.starts != first.starts
    answer = asyncio.run(run_turn(graph, "s1", "r", "ответ", resume_seq=1, on_event=done))
    done.check("qa", answer.reply)
    assert not chat.requests and len(chat.calls) == 2
    state = asyncio.run(graph.aget_state(config()))
    assert [m.content for m in state.values["messages"]] == [
        "?",
        paused.question["question"] + "\nВарианты: Проверить без ФГОС",
        "ответ",
        CLAIM,
    ]


def test_missing_data_keeps_draft_and_call_id():
    question = ask("Принять?", ["Изменить"], comment="Можно так.", draft="Текст для документа.")
    chat = Chat(
        messages=iter([ask("Укажите credits"), question, ask("Новый вопрос?")]),
    )
    graph = graph_with("generator", chat)
    events = Events()
    paused = asyncio.run(
        run_turn(graph, "s1", "r", "цель", action="generate", files=inputs("a.md"), on_event=events)
    )
    expected = "Можно так.\n\nПринять?\n\n«Текст для документа.»"
    events.check("missing_data", expected)
    assert paused.question["question"] == expected
    assert paused.question["options"] == ["Принять текст", "Изменить"]
    assert events.tokens == [expected] and not chat.requests and len(chat.calls) == 2
    again = Events()
    turn = asyncio.run(run_turn(graph, "s1", "r", "Принять текст", resume_seq=1, on_event=again))
    again.check("missing_data", turn.question["question"])
    assert not chat.requests and len(chat.calls) == 3
    response = chat.calls[-1][-1]
    assert isinstance(response, ToolMessage) and response.tool_call_id == answer_id(question)
    assert response.artifact == {"answer": "Текст для документа.", "option": True}


def proposal(reason):
    return call(
        "propose_change",
        edits=[{"course_id": "doc:a.md", "path": "credits", "value": 4}],
        rationale=reason,
    )


def test_confirm_explain_revise_reject():
    chat = Chat(
        messages=iter(
            [
                proposal("Как в таблице."),
                call("explain_draft", answer="В таблице 4 з.е."),
                proposal("Таблица 2."),
            ]
        ),
    )
    models = Models()
    models.by_role.update(generator=chat, reporter=reporter_chat(["Правки не внесены."]))
    graph, deps = make_graph(models, FILES)
    confirmations = []
    for seq, text in enumerate(["исправь", "почему?", "уточни номер таблицы"]):
        events = Events()
        turn = asyncio.run(
            run_turn(
                graph,
                "s1",
                "r",
                text,
                action="generate",
                files=inputs("a.md"),
                resume_seq=seq,
                on_event=events,
            )
        )
        q = turn.question
        events.check("confirmation", q["question"])
        assert events.tokens == [q["question"]] and not chat.requests and len(chat.calls) == seq + 1
        assert q["options"] == ["Применить", "Отклонить"]
        for section in [
            "Предлагаемое изменение:",
            "было «6», стало «4»",
            "Обоснование:",
            "Применить изменение?",
        ]:
            assert q["question"].count(section) == 1
        confirmations.append(q)
    first, explained, revised = confirmations
    assert first["change_id"] == explained["change_id"] != revised["change_id"]
    assert explained["question"] == "В таблице 4 з.е.\n\n" + first["question"]
    assert "Обоснование: Таблица 2." in revised["question"]
    events = Events()
    turn = asyncio.run(run_turn(graph, "s1", "r", "Отклонить", resume_seq=3, on_event=events))
    events.check("report", turn.reply)
    assert "отклонено пользователем" in turn.reply
    assert (asyncio.run(deps.stores.get_change("s1", revised["change_id"]))).status == "rejected"
    assert not chat.requests and len(chat.calls) == 3


def test_applied_change_supplies_actual_edit_to_reporter_once():
    generator = Chat(messages=iter([proposal("По таблице.")]))
    summary = "Трудоёмкость физики снижена с 6 до 4 з.е."
    reporter = reporter_chat(["Трудоёмкость физики ", "снижена с 6 до 4 з.е."])
    models = Models()
    models.by_role.update(generator=generator, reporter=reporter)
    graph, _ = make_graph(models, FILES)
    events = Events()
    paused = asyncio.run(
        run_turn(
            graph, "s1", "r", "исправь", action="generate", files=inputs("a.md"), on_event=events
        )
    )
    events.check("confirmation", paused.question["question"])
    assert not generator.requests and not reporter.requests
    done = Events()
    turn = asyncio.run(run_turn(graph, "s1", "r", "Применить", resume_seq=1, on_event=done))
    done.check("report", turn.reply)
    assert turn.reply.startswith(summary + "\n\nИзменение: внесено в данные.")
    assert len(reporter.requests) == 1 and not reporter.calls
    source = reporter.requests[0][1].content
    assert "Физика, трудоёмкость, з.е.: было «6», стало «4»" in source
    assert "doc:a.md" not in source and summary not in source
    replay = Events()
    assert (
        asyncio.run(run_turn(graph, "s1", "r", "Применить", resume_seq=1, on_event=replay)) == turn
    )
    replay.check("report", turn.reply)
    assert replay.tokens == [turn.reply] and len(reporter.requests) == 1


def render(chat, events, protocol, facts):
    async def scenario():
        token = current_stream.set(TurnStream(events, None))
        try:
            return await report_reply(chat, protocol, facts, ProseGuard([], []))
        finally:
            current_stream.reset(token)

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    "chunks",
    [
        ["", "\n \t "],
        ["Выполнено", "   \n", " 2."],
        ["a" * 199, "a не из протокола"],
    ],
)
def test_duplicate_or_empty_summary_is_never_published(chunks):
    protocol = "Данные. Выполнено 2.\n" + "a" * 200
    chat = reporter_chat(chunks)
    events = Events()
    assert render(chat, events, protocol, ["Выполнено 2."]) == protocol
    assert len(chat.requests) == 1 and events.tokens == [protocol]
    events.check("report", protocol)


@pytest.mark.parametrize(
    "bad",
    [
        ['{"message": null}'],
        ["[", '"tool_call", "assistant"]'],
        ["Итог. <think>черновик</think>"],
        ["viola", "tion."],
    ],
)
def test_reporter_schema_retry_and_original_formatting(bad):
    protocol = "Выполнено 2. Изменений нет."
    chat = reporter_chat(bad, ["Выполнено ", "2.\n", "\nИтог: ", "готово."])
    events = Events()
    reply = render(chat, events, protocol, ["Выполнено 2.", "Итог: готово."])
    assert len(chat.requests) == 2
    assert events.tokens[0] == "Выполнено 2.\n\nИтог:"
    assert reply == "Выполнено 2.\n\nИтог: готово.\n\n" + protocol
    events.check("report", reply)


def test_reporter_exhaustion(monkeypatch):
    monkeypatch.setattr(structured, "RETRY_DELAY", 0)
    protocol = "Проверка завершена."
    count = structured.PROVIDER_RETRIES + 1
    events = Events()
    chat = reporter_chat(*[["Кратко: ", ERROR] for _ in range(count)])
    assert render(chat, events, protocol, [protocol]) == protocol
    events.check("report", protocol, attempts=count + 1)
    assert events.tokens[-1] == protocol


def test_reporter_retries_private_errors_then_emits_only_the_protocol(monkeypatch):
    monkeypatch.setattr(structured, "RETRY_DELAY", 0)
    protocol = "Без замечаний: 2."
    events = Events()
    bad = ["Без замечаний: 22."]
    chat = reporter_chat(
        [failure(422)], [failure(429)], *[bad] * (structured.MAX_SCHEMA_RETRIES + 1)
    )
    assert render(chat, events, protocol, [protocol]) == protocol
    assert len(chat.requests) == 2 + structured.MAX_SCHEMA_RETRIES + 1
    events.check("report", protocol)
    assert events.tokens == [protocol]


@pytest.mark.parametrize(
    "chunks",
    [
        ["<th", "ink>черновик"],
        ["viola", "tion."],
        ["AI", "Message(content='черновик')"],
        ['{ "role"', ': "assistant" }'],
        ["2", "2."],
        [AIMessageChunk(content="", response_metadata={"finish_reason": "length"})],
    ],
)
def test_late_invalid_summary_replaced_without_leaking_suffix(chunks):
    events = Events()
    protocol = "Нарушений: 2."
    chat = reporter_chat(["Найдены нарушения. ", *chunks])
    assert render(chat, events, protocol, [protocol]) == protocol
    assert events.tokens == ["Найдены нарушения.", protocol]
    events.check("report", protocol, attempts=2)
    assert len(chat.requests) == 1


def test_check_and_fix_progress_and_protocol():
    docs = {**FILES, "b.md": ("rpd", rpd(title="Химия", credits=6))}
    models = Models(orchestrator=[decision(kind="check_and_fix")])
    models.by_role["generator"] = Chat(messages=iter([proposal("По таблице.")]))
    reporter = reporter_chat(["Найдены нарушения. ", "Изменение отклонено."])
    models.by_role["reporter"] = reporter
    graph, _ = make_graph(models, docs)
    events = Events()
    turn = asyncio.run(
        run_turn(graph, "s1", "r", "проверь и исправь", files=inputs(*docs), on_event=events)
    )
    q = turn.question
    events.check("confirmation", q["question"])
    assert q["question"].count("После этого документа к исправлению ещё: 1.") == 1
    assert q["options"][-1] == "Завершить исправления"
    stages = [e for e in events if e.type == "stage"]
    codes = [e.stage for e in stages]
    assert codes.index("ingest") < codes.index("orchestrator") < codes.index("check_select")
    for code in ["check_code", "check_llm"]:
        assert codes.index("check_select") < codes.index(code) < codes.index("check_assemble")
        counted = [e for e in stages if e.stage == code and e.total is not None]
        total = counted[0].total
        assert total == (3 if code == "check_code" else 6)
        assert [e.current for e in counted] == list(range(total + 1))
    assert codes.index("check_assemble") < codes.index("generate") < codes.index("confirm")
    for word in ["состав", "трудоёмкость", "РПД", "ФГОС"]:
        assert any(word in e.label for e in stages)
    assert all("doc:" not in e.label for e in stages)
    done = Events()
    turn = asyncio.run(
        run_turn(graph, "s1", "r", "Завершить исправления", resume_seq=1, on_event=done)
    )
    done.check("report", turn.reply)
    assert turn.reply.startswith("Найдены нарушения. Изменение отклонено.")
    assert turn.reply.count("Проверка завершена.") == 1
    assert len(reporter.requests) == 1 and not reporter.calls
    source = reporter.requests[0][1].content
    assert "отклонено пользователем" in source and "было «6», стало «4»" in source
    assert "Итог: есть нарушения." in source and "Без замечаний:" in source
    state = asyncio.run(graph.aget_state(config()))
    assert len(state.values["messages"]) == 4
    assert state.values["messages"][-1].content == turn.reply


def test_stages_require_real_tools():
    executed = []

    async def regulations(code):
        async def search_all_regulations(query: str):
            """Поиск по нормативам."""
            executed.append(query)
            return [{"text": "внутренний результат"}]

        return {"search_all_regulations": search_all_regulations}

    chat = qa(
        private=[
            call("get_plan_summary"),
            call("search_all_regulations", query="объём"),
            call("QAAnswer", answer=CLAIM),
        ],
    )
    models = Models()
    models.by_role["qa"] = chat
    graph, _ = make_graph(models, {"plan.md": ("plan", plan())}, regulations=regulations)
    events = Events()
    turn = asyncio.run(
        run_turn(graph, "s1", "r", "?", action="qa", files=inputs("plan.md"), on_event=events)
    )
    assert executed == ["объём"]
    labels = [e.label for e in events if e.type == "stage"]
    assert labels[-2:] == ["Изучаю учебный план…", "Ищу информацию в нормативных документах…"]
    events.check("qa", turn.reply)
    assert turn.reply == CLAIM


def test_resume_between_reply_and_history(monkeypatch):
    from edu_doc_agent.orchestration import graph as module

    original = module.remember

    async def fail_once(*args):
        monkeypatch.setattr(module, "remember", original)
        raise RuntimeError("до записи в историю")

    monkeypatch.setattr(module, "remember", fail_once)
    chat = qa()
    graph = graph_with("qa", chat)
    events = Events()
    with pytest.raises(RuntimeError, match="до записи"):
        asyncio.run(run_turn(graph, "s1", "r", "?", action="qa", on_event=events))
    saved = Events()
    turn = asyncio.run(run_turn(graph, "s1", "r", "?", on_event=saved))
    saved.check("qa", turn.reply)
    assert saved.tokens == [CLAIM]
    assert events.starts != saved.starts and not chat.requests and len(chat.calls) == 1


def test_reporter_releases_unique_prefix_before_eof():
    async def scenario():
        release, observed = asyncio.Event(), asyncio.Event()
        events = Events()

        async def collect(event):
            await events(event)
            if event.type == "token":
                observed.set()

        chat = reporter_chat(
            [
                [{"type": "reasoning", "text": "секрет"}, {"type": "tool_result", "text": "JSON"}],
                [{"type": "text", "text": " \0В документе найдена ошибка."}],
                release,
                [{"type": "output_text", "text": " Проверка "}, "выявила"],
                [{"type": "text", "text": " нарушение.\0  "}],
            ]
        )
        protocol = "Итог: есть нарушения.\n1. Ошибка в документе."
        token = current_stream.set(TurnStream(collect, None))
        try:
            task = asyncio.create_task(report_reply(chat, protocol, [protocol], ProseGuard([], [])))
            async with asyncio.timeout(10):
                await observed.wait()
                assert not task.done() and events.tokens == ["В документе найдена ошибка."]
                release.set()
                reply = await task
            events.check("report", reply)
            assert len(chat.requests) == 1 and not chat.calls
            assert reply == "В документе найдена ошибка. Проверка выявила нарушение.\n\n" + protocol
        finally:
            current_stream.reset(token)

    asyncio.run(scenario())


def test_recovery_before_interrupt_does_not_generate_twice(monkeypatch):
    from edu_doc_agent.orchestration import graph as module

    interrupt = module.interrupt

    def fail_once(payload):
        monkeypatch.setattr(module, "interrupt", interrupt)
        raise RuntimeError("до паузы")

    monkeypatch.setattr(module, "interrupt", fail_once)
    chat = Chat(
        messages=iter([decision(kind="unclear", question="Какие правила?")]),
    )
    graph = graph_with("orchestrator", chat)
    initial = Events()
    with pytest.raises(RuntimeError, match="до паузы"):
        asyncio.run(run_turn(graph, "s1", "r", "?", on_event=initial))
    recovered = Events()
    turn = asyncio.run(run_turn(graph, "s1", "r", "?", on_event=recovered))
    recovered.check("clarification", turn.question["question"])
    assert recovered.tokens == ["Какие правила?"]
    assert initial.starts != recovered.starts and not chat.requests and len(chat.calls) == 1


def test_concurrent_turns_keep_separate_callbacks():
    async def scenario():
        gate = asyncio.Barrier(2)

        async def run_one(session):
            events = Events()

            async def collect(event):
                await events(event)
                if event.type == "message_start":
                    await gate.wait()

            model = qa(private=[call("QAAnswer", answer=session)])
            turn = await run_turn(
                graph_with("qa", model), session, "r", "?", action="qa", on_event=collect
            )
            events.check("qa", turn.reply)
            assert turn.reply == session
            return events.starts[0].message_id

        async with asyncio.timeout(10):
            a, b = await asyncio.gather(run_one("Первый"), run_one("Второй"))
            assert a != b

    asyncio.run(scenario())
