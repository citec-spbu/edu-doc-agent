"""Оценка поиска по нормативам на золотом наборе (этап 4 #32).

    uv run python -m edu_doc_agent.retrieval.evaluate data/regulations/golden.yaml

Две метрики, обе — доля вопросов из золотого набора, на которые в нормативах есть ответ:

- «первым» — правильный пункт на первом месте выдачи;
- «в первых 5» — правильный пункт среди первых пяти (столько по умолчанию видит агент).

Сравниваются способы: только векторный, только полнотекстовый (слова запроса через ИЛИ и
через И) и гибрид с разным сочетанием слов и весом полнотекстового списка в RRF. Поиск идёт
по всем документам направления сразу — как `search_all_regulations`.

Второй разрез — по инструментам агента (гибрид с настройками по умолчанию): вопрос ищется с
тем же фильтром, что у инструмента, который находит правильный пункт (`search_fgos` — во
ФГОС, `search_federal_acts` — в законе и приказах, `search_prof_standards` — в профстандартах
и строках их перечня из ФГОС), и правильными считаются только пункты, которые этот
инструмент находит. Вопрос с ответами для нескольких инструментов проверяется каждым.
Вопросы без ответа (`relevant: []`) в метрики не входят: по ним видно, какое сходство с
запросом у первого результата, когда ответа нет. Нужны загруженный корпус и Ollama с моделью
эмбеддингов.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import median

import yaml

from edu_doc_agent.dao.regulations import TextMatch
from edu_doc_agent.retrieval.search import (
    FTS_MATCH,
    FTS_WEIGHT,
    Mode,
    RegulationHit,
    RegulationSearch,
)
from edu_doc_agent.retrieval.tools import PROF_STANDARD_KINDS

TOP = 5  # «в первых 5»
# тип документа -> инструмент агента, который ищет только в нём (retrieval.tools)
TOOLS = {
    "fgos": "search_fgos",
    "spbu_standard": "search_spbu_regulations",
    "federal_act": "search_federal_acts",
    "prof_standard": "search_prof_standards",
}
ALL_TOOL = "search_all_regulations"
# как инструменты фильтруют выдачу (retrieval.tools): search_prof_standards — по видам
# фрагментов, поэтому видит и строки перечня профстандартов из ФГОС («…:app:06.001»)
TOOL_FILTERS: dict[str, dict[str, list[str]]] = {
    "fgos": {"doc_types": ["fgos"]},
    "spbu_standard": {"doc_types": ["spbu_standard"]},
    "federal_act": {"doc_types": ["federal_act"]},
    "prof_standard": {"kinds": PROF_STANDARD_KINDS},
}
DEPTH = 10  # сколько результатов смотрим, чтобы показать место правильного пункта
FTS_WEIGHTS = (1.0, 0.25)
MATCH_NAMES: dict[TextMatch, str] = {"any": "ИЛИ", "all": "И"}


@dataclass
class Question:
    question: str
    direction: str
    relevant: list[str]  # id пунктов; «префикс*» — любой id с этим началом; [] — ответа нет


@dataclass
class Outcome:
    question: Question
    rank: int | None  # место первого правильного пункта (с 1) или None
    found: list[str]  # id первых результатов
    similarity: float | None = None  # сходство первого результата с вопросом


@dataclass(frozen=True)
class Variant:
    """Способ поиска для сравнения."""

    name: str
    mode: Mode
    fts_match: TextMatch | None = None
    fts_weight: float | None = None


def hybrid_name(match: TextMatch, weight: float) -> str:
    return f"гибрид, {MATCH_NAMES[match]}, вес текста {weight:g}"


def variants(weights: Sequence[float] = FTS_WEIGHTS) -> list[Variant]:
    out = [
        Variant("вектор", "vector"),
        Variant("текст, ИЛИ", "fts", "any"),
        Variant("текст, И", "fts", "all"),
    ]
    for match in MATCH_NAMES:
        out += [Variant(hybrid_name(match, w), "auto", match, w) for w in weights]
    return out


def load_golden(path: Path) -> list[Question]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    return [Question(q["question"], str(q["direction"]), list(q["relevant"])) for q in data]


def is_relevant(hit_id: str, relevant: Sequence[str]) -> bool:
    return any(hit_id.startswith(r[:-1]) if r.endswith("*") else hit_id == r for r in relevant)


def first_relevant(hits: Sequence[RegulationHit], relevant: Sequence[str]) -> int | None:
    """Место первого правильного результата; перечень засчитывается, если правильный пункт
    вошёл в него (`covers`)."""
    return next(
        (h.rank for h in hits if any(is_relevant(i, relevant) for i in [h.id, *h.covers])),
        None,
    )


def metrics(outcomes: Sequence[Outcome]) -> dict[str, float]:
    answerable = [o for o in outcomes if o.question.relevant]
    n = len(answerable) or 1
    return {
        "первым": sum(1 for o in answerable if o.rank == 1) / n,
        f"в первых {TOP}": sum(1 for o in answerable if o.rank is not None and o.rank <= TOP) / n,
    }


async def evaluate(
    search: RegulationSearch,
    questions: Sequence[Question],
    variant: Variant,
    doc_types: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
) -> list[Outcome]:
    outcomes = []
    for q in questions:
        doc_ids = await search.documents_for_direction(q.direction)
        hits = await search.search(
            q.question,
            doc_ids=doc_ids,
            doc_types=doc_types,
            kinds=kinds,
            top_k=DEPTH,
            mode=variant.mode,
            fts_match=variant.fts_match,
            fts_weight=variant.fts_weight,
        )
        similarity = hits[0].similarity if hits else None
        outcomes.append(
            Outcome(q, first_relevant(hits, q.relevant), [h.id for h in hits], similarity)
        )
    return outcomes


def split_by_type(
    questions: Sequence[Question], types: dict[str, str]
) -> dict[str, list[Question]]:
    """Вопросы для каждого инструмента: тип документа -> вопросы, где правильные — только
    пункты, которые этот инструмент находит: пункты документов своего типа, а у
    search_prof_standards — ещё строки перечня профстандартов из ФГОС («…:app:…»).
    Пункты незагруженных документов не учитываются."""
    out: dict[str, list[Question]] = {t: [] for t in TOOLS}
    for q in questions:
        by_type: dict[str, list[str]] = {}
        for r in q.relevant:
            doc_type = types.get(r.split(":", 1)[0])
            for tool in _tools_finding(r, doc_type):
                by_type.setdefault(tool, []).append(r)
        for doc_type, relevant in by_type.items():
            out[doc_type].append(Question(q.question, q.direction, relevant))
    return out


def _tools_finding(fragment_id: str, doc_type: str | None) -> list[str]:
    tools = [doc_type] if doc_type in TOOLS else []
    if doc_type == "fgos" and ":app:" in fragment_id:  # строка перечня профстандартов
        tools.append("prof_standard")
    return tools


async def evaluate_by_tool(
    search: RegulationSearch, questions: Sequence[Question], variant: Variant
) -> dict[str, list[Outcome]]:
    types = await search.document_types()
    return {
        doc_type: await evaluate(search, part, variant, **TOOL_FILTERS[doc_type])
        for doc_type, part in split_by_type(questions, types).items()
        if part
    }


def report(
    results: dict[str, list[Outcome]], by_tool: dict[str, list[Outcome]] | None = None
) -> str:
    modes = list(results)
    names = list(metrics([]))
    answerable = [o for o in results[modes[0]] if o.question.relevant]
    n = len(answerable)
    lines = [
        f"Вопросов с ответом: {n}. Доля вопросов, где правильный пункт…",
        "",
        "| Способ | " + " | ".join(names) + " |",
        "|---" * (len(names) + 1) + "|",
    ]
    for mode in modes:
        values = metrics(results[mode])
        cells = " | ".join(f"{values[name]:.0%} ({round(values[name] * n)})" for name in names)
        lines.append(f"| {mode} | {cells} |")
    lines += ["", "Место правильного пункта (— — нет в первых 10):", ""]
    lines += ["| # | Вопрос | " + " | ".join(modes) + " |", "|---" * (len(modes) + 2) + "|"]
    for i, o in enumerate(results[modes[0]]):
        if not o.question.relevant:
            continue
        cells = " | ".join(str(results[m][i].rank or "—") for m in modes)
        lines.append(f"| {i + 1} | {o.question.question} | {cells} |")
    # разбор — для способа, которым ищут агенты (гибрид с настройками по умолчанию)
    default = hybrid_name(FTS_MATCH, FTS_WEIGHT)
    main_mode = default if default in results else modes[-1]
    misses = [o for o in results[main_mode] if o.question.relevant and o.rank != 1]
    if misses:
        lines += ["", f"Правильный пункт не первым ({main_mode}):", ""]
        for o in misses:
            lines.append(f"- {o.question.question}")
            lines.append(f"  - ожидалось: {', '.join(o.question.relevant)}")
            lines.append(f"  - найдено: {', '.join(o.found[:5]) or '—'}")
    lines += _similarity_lines(results[main_mode], main_mode)
    if by_tool:
        lines += _tool_lines(results[main_mode], by_tool, main_mode)
    return "\n".join(lines)


def _tool_lines(
    everything: Sequence[Outcome], by_tool: dict[str, list[Outcome]], mode: str
) -> list[str]:
    """Таблица по инструментам агента и вопросы, где свой инструмент не нашёл первым."""
    names = list(metrics([]))
    lines = [
        "",
        f"По инструментам агента ({mode}): поиск только в документах своего типа",
        "",
        "| Инструмент | Вопросов | " + " | ".join(names) + " |",
        "|---" * (len(names) + 2) + "|",
    ]
    rows = [(f"{TOOLS[t]} ({t})", outcomes) for t, outcomes in by_tool.items()]
    rows.append((f"{ALL_TOOL} (все документы)", list(everything)))
    for name, outcomes in rows:
        values = metrics(outcomes)
        n = sum(1 for o in outcomes if o.question.relevant)
        cells = " | ".join(f"{values[m]:.0%} ({round(values[m] * n)})" for m in names)
        lines.append(f"| {name} | {n} | {cells} |")
    misses = [(t, o) for t, outcomes in by_tool.items() for o in outcomes if o.rank != 1]
    if misses:
        lines += ["", "Свой инструмент нашёл не первым:", ""]
        for doc_type, o in misses:
            lines.append(f"- {TOOLS[doc_type]}: {o.question.question} — место {o.rank or '—'}")
            lines.append(f"  - ожидалось: {', '.join(o.question.relevant)}")
            lines.append(f"  - найдено: {', '.join(o.found[:5]) or '—'}")
    return lines


def _similarity_lines(outcomes: Sequence[Outcome], mode: str) -> list[str]:
    """Сходство первого результата: с ответом и без — чтобы выбрать порог «не нашлось»."""

    def values(answerable: bool) -> list[float]:
        return sorted(
            o.similarity
            for o in outcomes
            if o.similarity is not None and bool(o.question.relevant) == answerable
        )

    found, missing = values(True), values(False)
    if not found:
        return []
    lines = [
        "",
        f"Сходство первого результата с вопросом ({mode}):",
        "",
        f"- есть ответ: от {found[0]:.2f} до {found[-1]:.2f}, медиана {median(found):.2f}",
    ]
    if missing:
        lines.append(f"- ответа нет: от {missing[0]:.2f} до {missing[-1]:.2f}")
        for o in outcomes:
            if not o.question.relevant and o.similarity is not None and o.found:
                lines.append(f"  - {o.question.question} — {o.similarity:.2f}, {o.found[0]}")
    return lines


async def _run(args: argparse.Namespace) -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from edu_doc_agent.config import get_settings
    from edu_doc_agent.dao.regulations import RegulationDAO
    from edu_doc_agent.llm.embeddings import OllamaEmbedder

    questions = load_golden(args.golden)
    settings = get_settings()
    engine = create_async_engine(settings.database_connection_url, poolclass=NullPool)
    try:
        dao = RegulationDAO(async_sessionmaker(engine, expire_on_commit=False))
        search = RegulationSearch(dao, OllamaEmbedder.from_settings(settings))
        found = variants(args.fts_weights)
        results = {v.name: await evaluate(search, questions, v) for v in found}
        default = hybrid_name(FTS_MATCH, FTS_WEIGHT)
        main = next((v for v in found if v.name == default), found[-1])
        by_tool = await evaluate_by_tool(search, questions, main)
    finally:
        await engine.dispose()
    text = report(results, by_tool)
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Оценка поиска по нормативам")
    parser.add_argument("golden", type=Path)
    parser.add_argument("--fts-weights", nargs="+", type=float, default=list(FTS_WEIGHTS))
    parser.add_argument("--out", type=Path, help="сохранить отчёт в Markdown")
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
