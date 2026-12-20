"""Граф оркестрации (ADR-0003): точка входа для воркера.

    start -> [ingest] -> orchestrator --> qa -> END
                             |
                             +-> check -> [generate] -> reporter -> END
                             +-> generate -> confirm -> ask_user -> apply_change -> reporter
                                    ^                                    |
                                    +------------ доработка -------------+

Вопросы пользователю задают агенты — оркестратор (в том числе код направления) и генератор —
вызовом `ask_user`. Узел `ask_user` ставит граф на паузу (`interrupt()`); ответ возвращается
агенту результатом его вызова, и агент продолжает с прежней работой (`work`). LLM-вызовы
вынесены из `ask_user`, поэтому при возобновлении они не повторяются. Вопрос и ответ попадают
в диалог сессии (`messages`).

Подтверждение изменения — кнопки «Применить» и «Отклонить»: нажатую кнопку обрабатывает код,
свой текст пользователя получает генератор.
"""

import openai
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, RetryPolicy, interrupt

from edu_doc_agent.dao.storage import FileStorageError
from edu_doc_agent.orchestration.agent import answer_message
from edu_doc_agent.orchestration.check import build_check_subgraph, fgos_codes, select_rules
from edu_doc_agent.orchestration.composition import ProseGuard
from edu_doc_agent.orchestration.corrected import apply_draft
from edu_doc_agent.orchestration.deps import GraphDeps, default_deps
from edu_doc_agent.orchestration.edits import (
    SELECTED,
    change_text,
    edit_groups,
    edit_text,
    group_texts,
    selected_groups,
)
from edu_doc_agent.orchestration.generation import build_generation_subgraph, keep_groups
from edu_doc_agent.orchestration.history import question_turn, remember
from edu_doc_agent.orchestration.ingest import UnknownDocumentError, ingest_error
from edu_doc_agent.orchestration.orchestrator import decide
from edu_doc_agent.orchestration.program import direction_codes, invalidate, session_id_of
from edu_doc_agent.orchestration.qa import build_qa_subgraph
from edu_doc_agent.orchestration.report import (
    attach_regulation_sources,
    change_report,
    check_facts,
    check_report,
    report_reply,
    save_protocol,
)
from edu_doc_agent.orchestration.state import (
    GraphInput,
    GraphOutput,
    GraphState,
    OutputFile,
    QuestionPayload,
    empty_scope,
    question,
)
from edu_doc_agent.orchestration.streaming import emit_stage, ready
from edu_doc_agent.orchestration.structured import ProviderFinishError
from edu_doc_agent.orchestration.tools import SessionTools, document_title
from edu_doc_agent.validation.findings import Finding

_APPLY = "Применить"
_REJECT = "Отклонить"
_STOP = "Завершить исправления"  # проверка с исправлением: остальные документы не исправлять
_ASK_TARGETS = ("orchestrator", "generate", "apply_change")
# кто задал вопрос (узел, который получает ответ) — имя автора реплики в диалоге
_AUTHORS = {
    "orchestrator": "orchestrator",
    "generate": "generator",
    "apply_change": "generator",
}


async def _ask_user(state: GraphState) -> Command:
    """Пауза с вопросом агента или подтверждением; ответ — в диалог и агенту, который спросил."""
    pending = state["pending"]
    assert pending is not None
    payload: QuestionPayload = {
        "type": pending["type"],
        "question": pending["question"],
        "options": pending["options"],
        "change_id": pending["change_id"],
    }
    if pending.get("edits"):
        payload["edits"] = pending["edits"]
    if _can_stop(state, pending["resume_to"]):  # вопрос генератора в проверке с исправлением
        payload["options"] = [*pending["options"], _STOP]
    response = interrupt(payload)
    resumes = state["resumes"] + 1
    if isinstance(response, dict) and {"message", "resume_seq"} <= response.keys():
        answer = response["message"]
        resume_seq = response["resume_seq"]
    else:
        answer = str(response)
        resume_seq = state.get("last_resume_seq", state["resumes"]) + 1
    update: dict = {
        "messages": question_turn(
            pending["question"], payload["options"], answer, _AUTHORS[pending["resume_to"]]
        ),
        "answer": answer,
        "resumes": resumes,
        "last_resume_seq": resume_seq,
        "pending": None,
    }
    if answer == _STOP and _can_stop(state, pending["resume_to"]):
        return Command(goto="apply_change", update=update)  # черновик отклоняется, отчёт
    if pending["call_id"]:
        reply = answer_message(pending["call_id"], answer, pending["options"], pending.get("draft"))
        update["work"] = [*state["work"], reply]
    return Command(goto=pending["resume_to"], update=update)


def _can_stop(state: GraphState, resume_to: str) -> bool:
    """На вопрос генератора в проверке с исправлением можно ответить «Завершить исправления»."""
    return resume_to == "generate" and state["kind"] == "check_and_fix"


def _choose_again(reason: str) -> Command:
    """Выбор правок не принят: тот же черновик снова, с причиной."""
    return Command(goto="confirm", update={"change_explanation": reason})


def _next_document(state: GraphState, *, stop: bool = False, update: dict | None = None) -> Command:
    """После решения по изменению: следующий документ проверки с исправлением или отчёт."""
    update = {
        **(update or {}),
        "fix_targets": [],
        "change_id": None,
        "change_explanation": None,
        "work": [],
        "work_agent": None,
    }
    if stop:
        update["fix_queue"] = []
    more = state["kind"] == "check_and_fix" and state["fix_queue"] and not stop
    return Command(goto="generate" if more else "reporter", update=update)


def build_graph(
    checkpointer: BaseCheckpointSaver | None = None, deps: GraphDeps | None = None
) -> CompiledStateGraph:
    deps = deps or default_deps()

    async def start(state: GraphState, config: RunnableConfig) -> dict:
        """Сброс полей запуска; данные сессии остаются."""
        invalidate(deps, session_id_of(config))
        return {
            "document_ids": state.get("document_ids", []),
            "ingested": state.get("ingested", []),
            "finding_ids": state.get("finding_ids", []),
            "change_ids": state.get("change_ids", []),
            "direction_code": state.get("direction_code"),
            "messages": [HumanMessage(state["message"])],  # запрос — в диалог сессии
            "summary": state.get("summary"),
            "kind": None,
            "scope": None,
            "pending": None,
            "answer": None,
            "resumes": 0,
            "last_resume_seq": 0,
            "work": [],
            "work_agent": None,
            "ingest_errors": [],
            "check_summary": None,
            "change_id": None,
            "change_explanation": None,
            "reply": None,
            "reply_kind": None,
            "files": [],
            "run_change_ids": [],
            "fix_queue": None,
            "fix_targets": [],
        }

    async def ingest(state: GraphState, config: RunnableConfig) -> dict:
        """Новые документы сессии. Документ с именем уже загруженного файла — его новая
        версия: прежний документ и его замечания убираются."""
        await emit_stage("ingest", label="Уточняю состав загруженных документов…")
        assert deps.ingestor is not None
        session_id = session_id_of(config)
        document_ids = list(state["document_ids"])
        finding_ids = list(state["finding_ids"])
        ingested = list(state["ingested"])
        errors = []
        files = state.get("input_files")
        if files is not None and state.get("files_are_snapshot", False):
            keys = {file["storage_key"] for file in files}
            if set(ingested) - keys:
                removed = [
                    d
                    for d in await deps.stores.list_documents(session_id)
                    if d.storage_key not in keys
                ]
                for document in removed:
                    await deps.stores.delete_document(session_id, document.document_id)
                live_ids = {file["document_id"] for file in files}
                document_ids = [i for i in document_ids if i in live_ids]
                # Program-wide findings can also depend on removed documents.
                await deps.stores.delete_findings(session_id, finding_ids)
                finding_ids = []
                # A previously superseded version becomes live when the latest is deleted.
                latest = {file["filename"]: file for file in files}
                restore = {
                    f["storage_key"]
                    for f in latest.values()
                    if f["document_id"] not in document_ids
                }
                ingested = [key for key in ingested if key not in restore]
            ingested = [key for key in ingested if key in keys]
        new_keys = {f["storage_key"] for f in files or []} - set(ingested)
        total = len(new_keys)
        for file in files or []:
            if file["storage_key"] not in new_keys:
                continue
            new_keys.remove(file["storage_key"])
            await emit_stage(
                "ingest", label="Разбираю документы", current=total - len(new_keys), total=total
            )
            try:
                document = await deps.ingestor.ingest(session_id, file)
            except (UnknownDocumentError, ValueError, OSError, FileStorageError) as error:
                errors.append(ingest_error(file["filename"], error))
                ingested.append(file["storage_key"])  # сообщается один раз, не на каждом запуске
                continue
            for old in await deps.stores.list_documents(session_id):
                if old.filename == document.filename and old.document_id != document.document_id:
                    await deps.stores.delete_document(session_id, old.document_id)
                    document_ids = [i for i in document_ids if i != old.document_id]
                    finding_ids = [i for i in finding_ids if not i.endswith(f":{old.document_id}")]
            await deps.stores.save_document(document)
            ingested.append(file["storage_key"])
            if document.document_id not in document_ids:
                document_ids.append(document.document_id)
        invalidate(deps, session_id)
        return {
            "document_ids": document_ids,
            "finding_ids": finding_ids,
            "ingested": ingested,
            "ingest_errors": errors,
        }

    def after_start(state: GraphState) -> str:
        files = state.get("input_files")
        if files is None:
            return "orchestrator"
        keys = {f["storage_key"] for f in files}
        ingested = set(state["ingested"])
        changed = (
            keys != ingested if state.get("files_are_snapshot", False) else bool(keys - ingested)
        )
        return "ingest" if changed else "orchestrator"

    async def session_tools(state: GraphState, config: RunnableConfig) -> SessionTools:
        rules = select_rules(deps.rules_dir, state["direction_code"], empty_scope())
        return SessionTools(
            deps.stores,
            session_id_of(config),
            rules,
            state["finding_ids"],
            state["change_ids"],
            state["direction_code"],
        )

    async def orchestrator(state: GraphState, config: RunnableConfig) -> dict:
        if state["document_ids"]:
            await emit_stage("orchestrator", label="Определяю состав образовательной программы…")
        tools = await session_tools(state, config)
        documents = await deps.stores.list_documents(session_id_of(config))
        titles = [
            d.data.title
            for d in documents
            if d.doc_type == "rpd" and getattr(d.data, "title", None)
        ]
        codes = direction_codes(documents)
        await emit_stage("orchestrator")
        return await decide(
            deps.models("orchestrator"),
            state,
            tools,
            titles,
            codes,
            fgos_codes(deps.rules_dir),
            documents,
        )

    async def confirm(state: GraphState, config: RunnableConfig) -> dict:
        await emit_stage("confirm")
        session_id = session_id_of(config)
        change = await deps.stores.get_change(session_id, state["change_id"])
        assert change is not None
        documents = await deps.stores.list_documents(session_id)
        titles = {d.document_id: document_title(d) for d in documents}
        options = [_APPLY, _REJECT]
        explanation = state["change_explanation"]  # ответ генератора на вопрос пользователя
        progress = ""
        if state["kind"] == "check_and_fix" and state["fix_queue"]:
            options.append(_STOP)
            progress = f"\nПосле этого документа к исправлению ещё: {len(state['fix_queue'])}."
        groups = group_texts(change, titles)
        example = "1" if len(groups) == 2 else f"1, {len(groups)}"
        choose = (
            f" Чтобы внести только часть правок, ответьте «{SELECTED}: {example}»."
            if len(groups) > 1
            else ""
        )
        text = (
            (f"{explanation}\n\n" if explanation else "")
            + change_text(change, titles)
            + progress
            + "\n\nПрименить изменение? Выберите вариант или напишите свой ответ: вопрос "
            f"или что доработать.{choose}"
        )
        text = await ready("confirmation", text)
        pending = question(
            "confirmation",
            text,
            "apply_change",
            options=options,
            change_id=change.id,
            edits=groups if len(groups) > 1 else None,
        )
        return {"pending": pending, "change_explanation": None}

    async def apply(state: GraphState, config: RunnableConfig) -> Command:
        session_id = session_id_of(config)
        answer = state["answer"]
        assert answer is not None
        if state["change_id"] is None:  # «Завершить исправления» на вопрос генератора
            assert answer == _STOP
            return _next_document(state, stop=True)
        change = await deps.stores.get_change(session_id, state["change_id"])
        assert change is not None
        selected = selected_groups(answer)
        if selected is not None:  # галочки: выбор обрабатывает код, без генератора
            total = len(edit_groups(change.edits))
            if not set(selected) <= set(range(1, total + 1)):
                return _choose_again(f"В черновике правки с номерами 1–{total}.")
            if not selected:  # отказ — кнопкой «Отклонить», а не пустым выбором
                return _choose_again(
                    f"Отметьте номера правок, которые нужно внести, или нажмите «{_REJECT}»."
                )
            if len(selected) == total:
                answer = _APPLY
            else:
                kept, problems = await keep_groups(
                    deps,
                    session_id,
                    state["run_id"],
                    state["direction_code"],
                    change,
                    set(selected),
                )
                if kept is None:
                    return _choose_again(
                        "Выбранные правки нельзя внести без остальных: " + "; ".join(problems)
                    )
                change = kept
        if answer in (_REJECT, _STOP):
            await deps.stores.save_change(change.model_copy(update={"status": "rejected"}))
            return _next_document(state, stop=answer == _STOP)
        if answer != _APPLY and selected is None:  # свой текст: решает генератор черновика
            # номера правок — как их видит пользователь: по группам, со связанными правками кода
            documents = await deps.stores.list_documents(session_id)
            shown = change_text(change, {d.document_id: document_title(d) for d in documents})
            note = HumanMessage(
                f"Черновик, который видит пользователь:\n{shown}\n\n"
                f"Ответ пользователя на черновик (не кнопка): {answer}"
            )
            return Command(goto="generate", update={"work": [*state["work"], note]})
        await emit_stage("apply_change")
        finding_ids, files = await apply_draft(
            deps, session_id, state["run_id"], change, state["direction_code"], state["finding_ids"]
        )
        update = {"finding_ids": finding_ids, "files": [*state["files"], *files]}
        if change.id != state["change_id"]:  # применён черновик из выбранных правок
            update["change_ids"] = [*state["change_ids"], change.id]
            update["run_change_ids"] = [*state["run_change_ids"], change.id]
        return _next_document(state, update=update)

    async def reporter(state: GraphState, config: RunnableConfig) -> dict:
        await emit_stage("report")
        session_id = session_id_of(config)
        parts = []
        facts = []
        if state["ingest_errors"]:
            parts.append(
                "Не удалось обработать файлы:\n"
                + "\n".join(f"- {e}" for e in state["ingest_errors"])
            )
        files: list[OutputFile] = list(state["files"])  # исправленные документы
        changes = [
            c
            for i in state["run_change_ids"]
            if (c := await deps.stores.get_change(session_id, i)) and c.status != "superseded"
        ]
        applied = [c for c in changes if c.status == "applied"]
        documents = await deps.stores.list_documents(session_id)
        titles = {d.document_id: document_title(d) for d in documents}
        if (summary := state["check_summary"]) is not None:
            # проверка с исправлением: найденное проверкой = открытые + снятые правками
            resolved = [Finding.model_validate(f) for c in applied for f in c.resolved_findings]
            fixes = [edit_text(e, titles) for c in applied for e in c.edits]
            fixes += [f"Документ: {note}" for c in applied for note in c.document_notes]
            findings = await deps.stores.get_findings(session_id, summary["finding_ids"])
            findings, resolved = await attach_regulation_sources(
                deps, findings, resolved, state["direction_code"]
            )
            saved = await save_protocol(
                deps, session_id, state["run_id"], summary, findings, resolved, fixes
            )
            files += [saved] if saved else []
            name = saved["filename"] if saved else None
            parts.append(check_report(summary, findings, name, resolved))
            facts += check_facts(summary, findings, resolved)
        if state["kind"] in ("change", "check_and_fix"):
            if not changes:
                parts.append("Изменений нет: нет исправимых нарушений или цели изменения.")
            else:
                after_check = summary is not None
                outcomes = [change_report(c, titles, after_check=after_check) for c in changes]
                parts += outcomes
                facts += outcomes
        protocol = "\n\n".join(parts)
        guard = ProseGuard(
            select_rules(deps.rules_dir, state["direction_code"], empty_scope()), documents
        )
        reply = await report_reply(deps.models("reporter"), protocol, facts, guard)
        return {"reply": reply, "reply_kind": "report", "files": files}

    async def remember_turns(state: GraphState) -> dict:
        """Ответ запуска — в диалог сессии; ранние реплики сворачиваются в краткое содержание."""
        author = "qa_agent" if state["kind"] == "question" else "reporter"
        return await remember(
            deps.models("summarizer"), state["messages"], state["summary"], state["reply"], author
        )

    def after_orchestrator(state: GraphState) -> str:
        if state["pending"] is not None:
            return "ask_user"
        return {"question": "qa", "change": "generate"}.get(state["kind"], "check")

    def after_check(state: GraphState) -> str:
        return "generate" if state["kind"] == "check_and_fix" else "reporter"

    async def after_generate(state: GraphState, config: RunnableConfig) -> str:
        if state["pending"] is not None:
            return "ask_user"
        if state["change_id"]:
            change = await deps.stores.get_change(session_id_of(config), state["change_id"])
            if change is not None and change.status == "draft":
                return "confirm"
        # изменение документа не удалось: проверка с исправлением переходит к следующему
        if state["kind"] == "check_and_fix" and state["fix_queue"]:
            return "generate"
        return "reporter"

    graph = StateGraph(GraphState, input_schema=GraphInput, output_schema=GraphOutput)
    graph.add_node("start", start)
    graph.add_node("ingest", ingest)
    # временная ошибка LLM, не снятая повторами клиента (ADR-0003): узел повторяется целиком
    llm_retry = RetryPolicy(max_attempts=3, retry_on=(openai.APIError, ProviderFinishError))
    graph.add_node("orchestrator", orchestrator, retry_policy=llm_retry)
    graph.add_node("ask_user", _ask_user, destinations=_ASK_TARGETS)
    graph.add_node("check", build_check_subgraph(deps))
    graph.add_node("generate", build_generation_subgraph(deps))
    graph.add_node("confirm", confirm)
    graph.add_node("apply_change", apply, destinations=("generate", "confirm", "reporter"))
    graph.add_node("qa", build_qa_subgraph(deps))
    graph.add_node("reporter", reporter, retry_policy=llm_retry)

    graph.add_edge(START, "start")
    graph.add_conditional_edges("start", after_start, ["ingest", "orchestrator"])
    graph.add_edge("ingest", "orchestrator")
    graph.add_conditional_edges(
        "orchestrator", after_orchestrator, ["ask_user", "qa", "check", "generate"]
    )
    graph.add_conditional_edges("check", after_check, ["generate", "reporter"])
    graph.add_conditional_edges(
        "generate", after_generate, ["ask_user", "confirm", "generate", "reporter"]
    )
    graph.add_edge("confirm", "ask_user")
    graph.add_node("remember", remember_turns)
    graph.add_edge("qa", "remember")
    graph.add_edge("reporter", "remember")
    graph.add_edge("remember", END)
    return graph.compile(checkpointer=checkpointer)
