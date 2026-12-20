"""Проверка черновика изменения: правила по данным после правки и опора правок.

Черновик проверяют правила `method: code`, затем `method: llm`, которые используют изменённые
поля. Опора правки — данные или ответ пользователя: текст целей, миссии, аннотации, результатов
обучения и нового раздела, новый код компетенции и удаление компетенции генератор не
придумывает.
"""

import dataclasses
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import get_args

from langchain_core.messages import BaseMessage
from pydantic import BaseModel

from edu_doc_agent.async_work import run_in_thread
from edu_doc_agent.extraction.codes import canonical_code
from edu_doc_agent.extraction.curriculum import CurriculumPlan
from edu_doc_agent.extraction.models import RPDExtraction
from edu_doc_agent.generation.document import heading_key
from edu_doc_agent.orchestration.agent import user_answer
from edu_doc_agent.orchestration.checker import check_rule
from edu_doc_agent.orchestration.deps import GraphDeps
from edu_doc_agent.orchestration.edits import (
    apply_edits,
    get_value,
    path_parts,
    renamed_code,
    rules_using,
    section_value,
    top_field,
)
from edu_doc_agent.orchestration.fields import field_title
from edu_doc_agent.orchestration.program import program_documents
from edu_doc_agent.orchestration.stores import ChangeEdit, StoredDocument
from edu_doc_agent.validation.catalog import Rule
from edu_doc_agent.validation.checks.competences import same_wording
from edu_doc_agent.validation.findings import Finding, finding_id
from edu_doc_agent.validation.runner import CheckResults, check_with_code
from edu_doc_agent.validation.units import plan_entries_for, units

# поля, текст которых пишет автор документа
RESOLVES = "будет снято замечание"  # последствие черновика: правило станет выполнено
REMAINS = "останется замечание"  # последствие черновика без части правок
_AUTHORED = re.compile(r"^(goals|mission|annotation|learning_outcomes(/\d+(/text)?)?)$")
_CODE_PATH = re.compile(r"^competences/\d+/code$")
# ссылки на компетенцию: код должен быть у одной из компетенций дисциплины или иметь опору
_LINK_PATH = re.compile(
    r"^(learning_outcomes/\d+/competence_codes(/\d+)?|assessments/\d+/competence_code"
    r"|indicators/\d+/competence_code)$"
)
_COMPETENCE = re.compile(r"^competences/(\d+)$")
_OUTCOME = re.compile(r"^learning_outcomes/(\d+)$")


def normal_path(path: str) -> str:
    """Путь правки в одной записи: «/goals/» и «goals» — одно поле."""
    return "/".join(str(p) for p in path_parts(path))


@dataclass
class DraftReview:
    consequences: list[str]
    problems: list[str]
    remaining: list[str]  # замечания цели, которые черновик не исправляет
    # замечания правил `method: llm`, которые на черновике проверены и выполнены
    passed: list[str] = dataclasses.field(default_factory=list)


def _violations(results: CheckResults) -> dict[str, Finding]:
    return {f.id: f for f in results.findings if f.status == "violation"}


def _item(line: str) -> str:
    """Место в сообщении нарушения: текст строки до первого «: » (код, строка плана, файл)."""
    return line.removeprefix("- ").split(": ", 1)[0].strip()


def new_places(before: str, after: str) -> list[str]:
    """Строки сообщения нарушения о местах, которых в нём не было. Правило уровня программы —
    одно нарушение со списком мест: новое расхождение внутри уже нарушенного правила иначе
    не видно по идентификатору нарушения."""
    known = {_item(line) for line in before.splitlines() if line.strip()}
    return [
        line.removeprefix("- ")
        for line in after.splitlines()
        if line.strip() and _item(line) not in known
    ]


async def review_draft(
    deps: GraphDeps,
    session_id: str,
    run_id: str,
    rules: list[Rule],
    documents: list[StoredDocument],
    edits: list[ChangeEdit],
    targets: list[str],
    *,
    optional: Sequence[str] = (),
    user_paths: Sequence[str] = (),
) -> DraftReview:
    """Последствия и проблемы черновика. Цель из `optional` может остаться (пользователь
    просит её не исправлять). Нарушение правила `method: llm` по тексту из `user_paths`
    (его дал пользователь) — предупреждение, а не проблема: решает пользователь."""
    draft, errors = apply_edits(documents, edits)
    if errors:
        return DraftReview([], errors, [])
    before, _ = program_documents(documents)
    after, texts = program_documents(draft)
    affected = {e.document_id for e in edits}
    old, new = [
        _violations(
            await run_in_thread(
                check_with_code,
                rules,
                p,
                session_id=session_id,
                run_id=run_id,
                document_ids=affected,
            )
        )
        for p in (before, after)
    ]
    using = rules_using(rules, {top_field(e.path) for e in edits})
    consequences = _hours(draft, edits)
    consequences += [
        f"{RESOLVES} «{f.rule_title}» ({f.course or 'программа'})"
        for fid, f in old.items()
        if fid not in new
    ]
    problems = [
        f"появится нарушение «{f.rule_title}» ({f.course}): {f.message}"
        for fid, f in new.items()
        if fid not in old
    ]
    problems += [
        f"в нарушении «{f.rule_title}» ({f.course or 'программа'}) появится: {'; '.join(added)}"
        for fid, f in new.items()
        if fid in old and (added := new_places(old[fid].message, f.message))
    ]
    remaining = [fid for fid in targets if fid in new]
    problems += [
        f"замечание {fid} осталось: {new[fid].message}" for fid in remaining if fid not in optional
    ]
    if problems:
        return DraftReview(consequences, problems, remaining)

    passed = []
    for rule in (r for r in using if r.method == "llm"):
        for unit in units(rule.applies_to, rule.doc_kinds, after):
            if unit.document_id not in affected:
                continue
            verdict = await check_rule(
                deps.models("checker"), deps.models("reviewer"), rule, unit, texts, after
            )
            if verdict.outcome.status == "passed":
                passed.append(finding_id(rule.id, unit.document_id))
            if verdict.outcome.status != "violation":
                continue  # not_checked: замечание, если оно есть, остаётся
            text = f"«{rule.title}» ({unit.course}): {verdict.outcome.message}"
            paths = [e.path for e in edits if top_field(e.path) in rule.fields]
            if paths and set(paths) <= set(user_paths):
                consequences.append(f"после правки будет нарушено {text} (текст дал пользователь)")
            else:
                problems.append(f"после правки нарушено {text}")
    return DraftReview(consequences, problems, remaining, passed)


def _hours(draft: list[StoredDocument], edits: list[ChangeEdit]) -> list[str]:
    """Пересчитанные часы строк таблицы трудоёмкости, которые меняет правка."""
    out = []
    for e in edits:
        parts = path_parts(e.path)
        if parts[0] != "workload_table" or len(parts) < 2 or e.op != "set":
            continue
        data = next(d.data for d in draft if d.document_id == e.document_id)
        row = get_value(data.model_dump(mode="json"), "/".join(map(str, parts[:2])))
        hours = sum(row.get("contact_hours", {}).values()) + sum(
            row.get("self_study_hours", {}).values()
        )
        out.append(f"всего часов в строке таблицы трудоёмкости: {hours:g}")
    return out


def fgos_wordings(rules: list[Rule]) -> dict[str, str]:
    """Формулировки компетенций ФГОС из правил каталога: канонический код → текст."""
    return {
        canonical_code(code): text
        for r in rules
        if r.check == "competence_wording_matches"
        for code, text in r.params.get("wordings", {}).items()
    }


def unsupported_edits(
    edits: list[ChangeEdit],
    answer_ids: list[str | None],
    documents: dict[str, StoredDocument],
    rules: list[Rule],
    history: list[BaseMessage],
    request: str = "",
) -> list[str]:
    """Правки без опоры в данных или в ответе пользователя (`answer_ids` — answer_id правок,
    ответ ищется по вызову ask_user в работе агента). `request` — просьба пользователя: правка
    авторского текста — в том поле, которое она называет."""
    plan = next((d.data for d in documents.values() if isinstance(d.data, CurriculumPlan)), None)
    wordings = fgos_wordings(rules)
    problems = []
    for whole, answer_id in zip(edits, answer_ids, strict=True):
        whole = whole.model_copy(update={"path": normal_path(whole.path)})
        answer = user_answer(history, answer_id)
        given = answer["answer"].strip() if answer else None
        plan_edit = isinstance(documents[whole.document_id].data, CurriculumPlan)
        if plan_edit and (answer is None or not _value_in(whole.new, given or "")):
            problems.append(
                f"{whole.path}: учебный план — источник истины, его не меняй: исправь документ, "
                "который с ним расходится; менять план можно, только если об этом попросил "
                "пользователь и новое значение есть в его ответе (укажи answer_id ответа)"
            )
        problems += _shrunk_list_problem(whole) + _other_field_problem(whole, request)
        problems += _existing_section_problem(whole, documents[whole.document_id])
        for e in _elements(whole):
            problems += _edit_problems(e, whole is not e, given, answer is not None, answer_id)
            grounding = _grounding_problems(e, documents, plan, wordings, given)
            problems += grounding
            if not grounding and whole.path == "competences" and renamed_code(e):
                problems.append(
                    f"Измени код по пути {e.path}/code (set) вместо замены всего списка "
                    "competences, чтобы вместе с кодом обновились ссылки на него"
                )
            problems += _total_row_problem(e, documents[e.document_id])
    return problems


# авторские поля и слова, которыми их называет пользователь
_FIELD_WORDS = {
    "goals": re.compile(r"\bцел(ь|и|ей|ям|ями|ях)\b", re.IGNORECASE),
    "mission": re.compile(r"\bмисси\w*", re.IGNORECASE),
    "annotation": re.compile(r"\bаннотаци\w*", re.IGNORECASE),
    "learning_outcomes": re.compile(r"\bрезультат\w* обучения", re.IGNORECASE),
}


def _other_field_problem(e: ChangeEdit, request: str) -> list[str]:
    """Просьба называет авторское поле, а правка меняет другое: «замени цели» — не повод
    переписать результаты обучения, даже если раздела целей в документе нет."""
    field = top_field(e.path)
    named = [f for f, words in _FIELD_WORDS.items() if words.search(request)]
    if field not in _FIELD_WORDS or not named or field in named:
        return []
    wanted = ", ".join(f"«{field_title(f)}» ({f})" for f in named)
    return [
        f"{e.path}: пользователь просит изменить {wanted}, а правка меняет "
        f"«{field_title(field)}». Правь названное поле (set), даже если в данных оно пустое; "
        "раздел добавляй (add_section), только если в документе его нет"
    ]


def _existing_section_problem(e: ChangeEdit, document: StoredDocument) -> list[str]:
    """Новый раздел с заголовком раздела, который в документе уже есть: получился бы второй
    такой же раздел. Текст есть в данных — правится поле этого раздела."""
    section = section_value(e.new) if e.op == "add_section" else None
    if not isinstance(section, dict):
        return []
    key = heading_key(section["title"])
    headings = [
        ln.lstrip("#").strip() for ln in (document.text or "").split("\n") if ln.startswith("#")
    ]
    same = next((h for h in headings if heading_key(h) == key), None)
    if same:
        sources = getattr(document.data, "sources", None) or {}
        fields = [
            f for f, ref in sources.items() if ref.section and heading_key(ref.section) == key
        ]
        where = f": измени поле {', '.join(fields)} (set)" if fields else ": измени его текст"
        return [f"раздел «{section['title']}» в документе уже есть, новый не добавляй{where}"]
    # раздел авторского поля под другим заголовком: «Цели дисциплины» при «1.1. Цели и задачи»
    for field, words in _FIELD_WORDS.items():
        if words.search(section["title"]) and (
            h := next((h for h in headings if words.search(h)), None)
        ):
            return [
                f"раздел «{h}» в документе уже есть, второй такой не добавляй: измени поле "
                f"{field} (set), даже если в данных оно пустое — что внести в файл вручную, "
                "сообщит перенос правок"
            ]
    return []


def _shrunk_list_problem(e: ChangeEdit) -> list[str]:
    """Замена списка целиком, после которой элементов меньше: удаление скрыто в замене."""
    if e.op != "set" or not isinstance(e.old, list) or not isinstance(e.new, list):
        return []
    if len(e.new) >= len(e.old):
        return []
    return [
        f"{e.path}: правка заменяет весь список «{field_title(top_field(e.path))}» и убирает "
        f"элементов: {len(e.old) - len(e.new)}. Меняй элементы по одному (путь с номером), "
        "удаляй явно (remove) и только если об этом просил пользователь"
    ]


def _elements(e: ChangeEdit) -> list[ChangeEdit]:
    """Правки элементов, если правка заменяет список целиком: опора каждого нового значения
    проверяется так же, как при правке элемента."""
    if e.op != "set" or not isinstance(e.new, list) or not isinstance(e.old, list):
        return [e]
    out = []
    for i, item in enumerate(e.new):
        if i >= len(e.old):
            out.append(e.model_copy(update={"op": "append", "old": None, "new": item}))
        elif item != e.old[i]:
            out.append(e.model_copy(update={"path": f"{e.path}/{i}", "old": e.old[i], "new": item}))
    out += [
        e.model_copy(update={"path": f"{e.path}/{i}", "op": "remove", "old": e.old[i], "new": None})
        for i in range(len(e.new), len(e.old))
    ]
    return out


def _edit_problems(
    e: ChangeEdit, part: bool, given: str | None, answered: bool, answer_id: str | None
) -> list[str]:
    """Авторский текст и удаление компетенции — только по ответу пользователя. `part` —
    элемент списка, который правка заменяет целиком."""
    problems = []
    if e.op == "add_section" or (e.op != "remove" and _AUTHORED.match(e.path)):
        problems += _authored_problem(e, given, answer_id, part)
    if e.op == "remove" and _COMPETENCE.match(e.path) and not answered:
        problems.append(
            f"{e.path}: компетенцию не удаляй без согласия пользователя — спроси его "
            "(ask_user) и укажи answer_id ответа; если код ошибочный, исправь код"
        )
    if e.op == "remove" and _OUTCOME.match(e.path) and not answered:
        problems.append(
            f"{e.path}: результат обучения — текст автора документа, не удаляй его без "
            "согласия пользователя (ask_user, answer_id ответа)"
        )
    return problems


def _value_in(value: object, answer: str) -> bool:
    """Новое значение правки названо в ответе пользователя: число или текст целиком."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return True  # составное значение: достаточно ответа пользователя
    if isinstance(value, int | float):
        text = f"{value:g}"
        forms = {text, text.replace(".", ",")}
        return any(re.search(rf"(?<![\d.,]){re.escape(f)}(?![\d]|[.,]\d)", answer) for f in forms)
    return " ".join(value.split()).casefold() in " ".join(answer.split()).casefold()


def _total_row_problem(e: ChangeEdit, document: StoredDocument) -> list[str]:
    """У итоговой строки таблицы трудоёмкости семестра нет (`WorkloadRow.semester`)."""
    m = re.match(r"^workload_table/(\d+)/semester$", e.path)
    rows = getattr(document.data, "workload_table", None) or []
    if e.op != "set" or m is None or int(m.group(1)) >= len(rows):
        return []
    if not rows[int(m.group(1))].is_total or e.new is None:
        return []
    return [
        f"{e.path}: это итоговая строка таблицы трудоёмкости, семестра у неё нет — не меняй "
        "её семестр, исправь строки семестров"
    ]


def _grounding_problems(
    e: ChangeEdit,
    documents: dict[str, StoredDocument],
    plan: CurriculumPlan | None,
    wordings: dict[str, str],
    given: str | None,
) -> list[str]:
    """Новый код компетенции — из учебного плана, формулировки ФГОС или ответа пользователя."""
    code = _new_code(e)
    if code is None or _code_grounded(e, code, documents[e.document_id], plan, wordings, given):
        return []
    where = "учебного плана нет" if plan is None else "в учебном плане у дисциплины его нет"
    return [
        f"{e.path}: код {code} не подтверждён ({where}, формулировка компетенции в "
        "документе не совпадает с формулировкой этого кода во ФГОС) — спроси код у "
        "пользователя (ask_user, варианты в options) и укажи answer_id ответа"
    ]


def user_paths(
    edits: list[ChangeEdit], answer_ids: list[str | None], history: list[BaseMessage]
) -> list[str]:
    """Пути правок, значение которых дал или одобрил пользователь."""
    return [
        e.path
        for e, answer_id in zip(edits, answer_ids, strict=True)
        if user_answer(history, answer_id) is not None
    ]


def _text_of(value: object) -> str | None:
    text = value.get("text") if isinstance(value, dict) else value
    return text if isinstance(text, str) else None


def _authored_problem(
    e: ChangeEdit, given: str | None, answer_id: str | None, part: bool = False
) -> list[str]:
    """Текст правки — ответ пользователя как есть; у элемента списка, заменённого целиком,
    — часть ответа."""
    new, old = _text_of(e.new), _text_of(e.old) or ""
    if new is not None and not new.strip() and old.strip() and given is None:
        return [
            f"{e.path}: текст автора документа не стирай без согласия пользователя — спроси "
            "его (ask_user) и укажи answer_id ответа"
        ]
    if new is None or not new.strip() or new.split() == old.split():
        return []
    if given is None:
        return [
            f"{e.path}: новый текст не придумывай — возьми его из ответа пользователя или "
            "предложи свой вариант (ask_user, текст целиком в draft) и укажи answer_id ответа"
        ]
    if part and " ".join(new.split()) in " ".join(given.split()):
        return []
    if given != new.strip():
        return [
            f"{e.path}: текст не совпадает с ответом {answer_id}. Записывай ответ пользователя "
            "как есть; если ты его доработал, предложи итоговый текст (ask_user, draft) и укажи "
            "answer_id того ответа"
        ]
    return []


def _code_grounded(
    e: ChangeEdit,
    code: str,
    course: StoredDocument,
    plan: CurriculumPlan | None,
    wordings: dict[str, str],
    given: str | None,
) -> bool:
    """Код из строк учебного плана дисциплины, по формулировке ФГОС или от пользователя;
    у ссылки на компетенцию — ещё и код компетенции этой дисциплины."""
    key = canonical_code(code)
    own = {canonical_code(c.code) for c in getattr(course.data, "competences", None) or []}
    if _LINK_PATH.match(e.path) and key in own:
        return True
    rows = plan_entries_for(course.data, plan) if isinstance(course.data, RPDExtraction) else ()
    if key in {canonical_code(c) for row in rows for c in row.competences}:
        return True
    wording, reference = _wording(e, course), wordings.get(key)
    if wording and reference and same_wording(wording, reference):
        return True
    return given is not None and canonical_code(given) == key


def _new_code(e: ChangeEdit) -> str | None:
    """Новый код компетенции, если правка его вводит."""
    if e.op == "remove":
        return None
    if (_CODE_PATH.match(e.path) or _LINK_PATH.match(e.path)) and isinstance(e.new, str):
        return e.new
    if isinstance(e.new, dict) and (e.path == "competences" or _COMPETENCE.match(e.path)):
        old = e.old.get("code") if isinstance(e.old, dict) else None
        code = e.new.get("code")
        return code if isinstance(code, str) and code != old else None
    return None


def _wording(e: ChangeEdit, document: StoredDocument) -> str | None:
    """Формулировка компетенции, код которой меняет правка."""
    if isinstance(e.new, dict) and isinstance(e.new.get("name"), str):
        return e.new["name"]
    m = re.match(r"^competences/(\d+)", e.path)
    data = document.data
    if m and isinstance(data, RPDExtraction) and int(m.group(1)) < len(data.competences):
        return data.competences[int(m.group(1))].name
    return None


def _model_fields(model: type[BaseModel], seen: set[type]) -> set[str]:
    """Имена полей модели данных и вложенных моделей."""
    if model in seen:
        return set()
    seen.add(model)
    names = set(model.model_fields)
    for field in model.model_fields.values():
        stack = [field.annotation]
        while stack:
            tp = stack.pop()
            if isinstance(tp, type) and issubclass(tp, BaseModel):
                names |= _model_fields(tp, seen)
            stack += list(get_args(tp))
    return names


# служебные слова итогов проверки: в тексте пользователю — «нарушение», «не проверено»
_STATUS_NAMES = {"violation", "not_checked", "passed", "fixable", "needs_human", "answer_id"}


def internal_name_set(
    rules: list[Rule], documents: list[StoredDocument], ids: Sequence[str] = ()
) -> set[str]:
    seen: set[type] = set()
    names = {r.id for r in rules} | {d.document_id for d in documents} | set(ids) | _STATUS_NAMES
    for d in documents:
        names |= _model_fields(type(d.data), seen)
    return names


def _contains_name(text: str, name: str) -> bool:
    return bool(name) and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text) is not None


def internal_identifiers(
    texts: list[str],
    rules: list[Rule],
    documents: list[StoredDocument],
    ids: Sequence[str] = (),
) -> list[str]:
    """ID документов, правил и различимые ID вызовов в текстах для пользователя.

    Поля данных и служебные слова не проверяются: в тексте документа это обычные слова.
    Числовые ID вызовов неотличимы от дат, объёмов и номеров разделов."""
    names = {r.id for r in rules} | {d.document_id for d in documents}
    names |= {i for i in ids if i and not i.isdecimal()}
    text = "\n".join(texts)
    return sorted(n for n in names if _contains_name(text, n))


def internal_names(
    texts: list[str],
    rules: list[Rule],
    documents: list[StoredDocument],
    ids: Sequence[str] = (),
) -> list[str]:
    """Служебные имена в текстах для пользователя: ID правил, документов и вызовов (`ids`),
    поля данных, служебные слова итогов проверки."""
    names = internal_name_set(rules, documents, ids)
    text = "\n".join(texts)
    return sorted(n for n in names if _contains_name(text, n))
