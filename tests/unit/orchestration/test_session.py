"""Вход воркера `run_turn`: новый запрос, ответ на вопрос графа, повтор после сбоя, отмена."""

import asyncio

import pytest
from graph_helpers import Models, decision, inputs, make_graph, rpd
from langgraph.types import Interrupt

from edu_doc_agent.orchestration.session import RunStateError, Turn, _turn, run_turn

FILES = {"a.md": ("rpd", rpd(title="Физика"))}


def unclear():
    return decision(kind="unclear", question="Какие дисциплины проверить?", options=["Все"])


def turn(graph, run_id: str, message: str, resume_seq: int = 0, **kw) -> Turn:
    return asyncio.run(run_turn(graph, "s1", run_id, message, resume_seq=resume_seq, **kw))


def test_answer_and_repeated_calls_do_not_redo_work() -> None:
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

    done = turn(graph, "r1", "Все", resume_seq=1)
    assert done.question is None and "Итог:" in (done.reply or "")
    # повтор ответа: готовый итог, ответ второй раз не принимается
    assert turn(graph, "r1", "Все", resume_seq=1) == done
    assert len(models.calls("orchestrator")) == 2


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
