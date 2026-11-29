"""Вход воркера `run_turn`: новый запрос, ответ на вопрос графа, повтор после сбоя, отмена."""

import asyncio

import pytest
from graph_helpers import Models, config, decision, inputs, make_graph, rpd, run
from langchain_core.messages import HumanMessage
from langgraph.types import Command, Interrupt

from edu_doc_agent.orchestration import graph as graph_module
from edu_doc_agent.orchestration.session import RunStateError, Turn, _turn, run_turn

FILES = {"a.md": ("rpd", rpd(title="Физика"))}


def unclear():
    return decision(kind="unclear", question="Какие дисциплины проверить?", options=["Все"])


def turn(graph, run_id: str, message: str, resume_seq: int = 0, **kw) -> Turn:
    return asyncio.run(run_turn(graph, "s1", run_id, message, resume_seq=resume_seq, **kw))


@pytest.mark.parametrize("resume_seq", [1, 2])
def test_answer_and_repeated_calls_do_not_redo_work(resume_seq: int) -> None:
    models = Models(orchestrator=[unclear(), decision(kind="check")])
    graph, _ = make_graph(models, FILES)

    paused = turn(graph, "r1", "проверь", files=inputs("a.md"))
    assert paused.question == {
        "type": "clarification",
        "question": "Какие дисциплины проверить?",
        "options": ["Все"],
        "change_id": None,
    }
    # повтор того же вызова (воркер упал после паузы): тот же вопрос без вызова модели
    assert turn(graph, "r1", "проверь", files=inputs("a.md")) == paused
    assert len(models.calls("orchestrator")) == 1

    done = turn(graph, "r1", "Все", resume_seq=resume_seq)
    assert done.question is None and "Итог:" in (done.reply or "")
    # повтор ответа: готовый итог, ответ второй раз не принимается
    assert turn(graph, "r1", "Все", resume_seq=resume_seq) == done
    assert len(models.calls("orchestrator")) == 2


def test_repeated_answer_with_sequence_gap_preserves_next_question() -> None:
    models = Models(
        orchestrator=[
            unclear(),
            decision(kind="unclear", question="Какие правила применить?"),
            decision(kind="check"),
        ],
    )
    graph, _ = make_graph(models, FILES)
    turn(graph, "r1", "проверь", files=inputs("a.md"))

    paused = turn(graph, "r1", "Все", resume_seq=2)
    assert paused.question and paused.question["question"] == "Какие правила применить?"
    assert turn(graph, "r1", "Все", resume_seq=2) == paused
    assert len(models.calls("orchestrator")) == 2

    done = turn(graph, "r1", "Все правила", resume_seq=4)
    assert done.question is None and done.reply


def test_retry_of_accepted_answer_continues_from_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decide = graph_module.decide
    fail = False

    async def fail_once(*args, **kwargs) -> dict:
        nonlocal fail
        if fail:
            fail = False
            raise RuntimeError("сбой после сохранения ответа")
        return await decide(*args, **kwargs)

    monkeypatch.setattr(graph_module, "decide", fail_once)
    graph, _ = make_graph(Models(orchestrator=[unclear(), decision(kind="check")]), FILES)
    turn(graph, "r1", "проверь", files=inputs("a.md"))
    fail = True

    with pytest.raises(RuntimeError, match="сбой после сохранения ответа"):
        turn(graph, "r1", "Все", resume_seq=2)
    state = asyncio.run(graph.aget_state(config()))
    assert state.next == ("orchestrator",)

    done = turn(graph, "r1", "Все", resume_seq=2)

    assert done.question is None and done.reply
    state = asyncio.run(graph.aget_state(config()))
    assert [m.content for m in state.values["messages"] if isinstance(m, HumanMessage)] == [
        "проверь",
        "Все",
    ]


def test_legacy_checkpoint_uses_count_of_answers() -> None:
    models = Models(
        orchestrator=[
            unclear(),
            decision(kind="unclear", question="Какие правила применить?"),
            decision(kind="check"),
        ],
    )
    graph, _ = make_graph(models, FILES)
    turn(graph, "r1", "проверь", files=inputs("a.md"))
    paused, _ = run(graph, Command(resume="Все"))

    # Старый checkpoint содержит счётчик ответов без номера последнего шага.
    saver = graph.checkpointer
    saved = saver.get_tuple(config())
    assert saved is not None and saved.parent_config
    saved.checkpoint["channel_values"].pop("last_resume_seq")
    saved.checkpoint["channel_versions"].pop("last_resume_seq")
    saver.put(saved.parent_config, saved.checkpoint, saved.metadata, {})

    repeated = turn(graph, "r1", "Все", resume_seq=1)
    assert repeated.question == paused.interrupts[0].value
    assert len(models.calls("orchestrator")) == 2

    done = turn(graph, "r1", "Все правила", resume_seq=3)
    assert done.question is None and done.reply
    assert turn(graph, "r1", "Все правила", resume_seq=3) == done


def test_new_run_drops_the_unanswered_question() -> None:
    models = Models(orchestrator=[unclear(), decision(kind="check")])
    graph, _ = make_graph(models, FILES)
    turn(graph, "r1", "проверь", files=inputs("a.md"))  # запуск r1 отменён на вопросе

    done = turn(graph, "r2", "проверь всё")

    assert done.question is None and done.reply
    # новый запрос — реплика диалога, а не ответ на вопрос r1
    assert models.calls("orchestrator")[1][-1].content == "проверь всё"


def test_answer_needs_a_waiting_question_of_the_same_run() -> None:
    graph, _ = make_graph(Models(orchestrator=[decision(kind="check")]), FILES)
    turn(graph, "r1", "проверь", files=inputs("a.md"))

    with pytest.raises(RunStateError, match="не ждёт ответа"):
        turn(graph, "r1", "Все", resume_seq=1)
    with pytest.raises(RunStateError, match="запуск r1"):
        turn(graph, "r2", "Все", resume_seq=1)


def test_files_are_returned_on_pause() -> None:
    file = {
        "storage_key": "k",
        "filename": "a (исправлено).docx",
        "kind": "corrected_document",
        "derived_from": "a.docx",
        "derived_from_id": "d1",
    }
    question = {"type": "confirmation", "question": "?", "options": [], "change_id": "c2"}

    paused = _turn({"files": [file]}, [Interrupt(value=question)])

    assert paused == Turn(reply=None, question=question, files=[file])
