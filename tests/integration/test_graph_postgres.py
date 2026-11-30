"""Граф на PostgreSQL: общий пул для состояния графа и данных сессии, пауза и ответ."""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from edu_doc_agent.orchestration.deps import GraphDeps
from edu_doc_agent.orchestration.session import connection_pool, postgres_graph, run_turn
from tests.integration.dao.support import Database

sys.path.insert(0, str(Path(__file__).parents[1] / "unit" / "orchestration"))
from graph_helpers import RULES_DIR, Ingestor, Models, decision, inputs, rpd  # noqa: E402

pytestmark = pytest.mark.integration


def test_paused_run_resumes_from_postgres(database: Database, tmp_path: Path) -> None:
    models = Models(
        orchestrator=[
            decision(kind="unclear", question="Какие дисциплины проверить?", options=["Все"]),
            decision(kind="check"),
        ]
    )
    ingestor = Ingestor({"a.md": ("rpd", rpd(title="Физика"))})
    conn = database.url.set(drivername="postgresql").render_as_string(hide_password=False)
    for _ in range(2):
        initialized = subprocess.run(
            [sys.executable, "-m", "edu_doc_agent.orchestration.init_db"],
            cwd=tmp_path,
            env={"DATABASE_URL": conn},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert initialized.returncode == 0, initialized.stderr

    def deps(store) -> GraphDeps:
        return GraphDeps(models=models, store=store, ingestor=ingestor, rules_dir=RULES_DIR)

    async def scenario():
        async with connection_pool(conn) as pool:
            async with postgres_graph(pool, deps=deps) as graph:
                paused = await run_turn(graph, "s1", "r1", "проверь", files=inputs("a.md"))
            # новый граф на том же пуле — как другой процесс воркера после паузы
            async with postgres_graph(pool, deps=deps) as graph:
                done = await run_turn(graph, "s1", "r1", "Все", resume_seq=1)
        return paused, done

    paused, done = asyncio.run(scenario())

    assert paused.question is not None and paused.question["type"] == "clarification"
    assert done.question is None and "Итог:" in (done.reply or "")
    assert ingestor.paths == ["a.md"]  # документ обработан один раз
