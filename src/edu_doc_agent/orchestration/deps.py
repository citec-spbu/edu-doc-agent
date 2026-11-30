"""Модели и службы, которые использует граф. В тестах подменяются."""

from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore

from edu_doc_agent.dao.storage import FileStorage
from edu_doc_agent.orchestration.ingest import DocumentIngestor, ExtractionIngestor
from edu_doc_agent.orchestration.stores import SessionStores

# каталог правил репозитория: не зависит от рабочей директории воркера
RULES_DIR = Path(__file__).resolve().parents[3] / "rules"
CACHED_SESSIONS = 16  # сессий в кэше документов процесса

# роль агента → чат-модель: orchestrator, checker, reviewer, generator, qa, reporter
ModelFactory = Callable[[str], BaseChatModel]
# код направления (или None) → инструменты поиска по нормативам по именам ADR-0003
RegulationTools = Callable[[str | None], Awaitable[dict[str, Callable[..., Awaitable[Any]]]]]


class SessionCache(OrderedDict[str, Any]):
    """Документы программы по сессиям; давно не используемые вытесняются."""

    def get(self, key: str, default: Any = None) -> Any:
        if key in self:
            self.move_to_end(key)
        return super().get(key, default)

    def __setitem__(self, key: str, value: Any) -> None:
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > CACHED_SESSIONS:
            self.popitem(last=False)


@dataclass
class GraphDeps:
    models: ModelFactory
    store: BaseStore = field(default_factory=InMemoryStore)
    # None — извлечение модулем `extraction/` из файлов `storage`
    ingestor: DocumentIngestor | None = None
    rules_dir: Path = RULES_DIR
    regulations: RegulationTools | None = None
    # файлы сессии: входные документы, протокол проверки, исправленные документы
    storage: FileStorage | None = None
    # документы программы по сессиям: кэш процесса, его сбрасывает запись документов
    cache: SessionCache = field(default_factory=SessionCache, repr=False)

    def __post_init__(self) -> None:
        if self.ingestor is None:
            self.ingestor = ExtractionIngestor(self.storage)

    @property
    def stores(self) -> SessionStores:
        return SessionStores(self.store)


def default_deps(
    store: BaseStore | None = None,
    *,
    storage: FileStorage | None = None,
    models: ModelFactory | None = None,
    rules_dir: Path = RULES_DIR,
) -> GraphDeps:
    """Модели из настроек `llm/`, поиск по нормативам из `retrieval/`, если он доступен,
    файлы — в `storage` (по умолчанию локальное хранилище из настроек). Модель одной роли
    создаётся один раз: у каждой свой HTTP-клиент."""
    from edu_doc_agent.config import get_settings
    from edu_doc_agent.dao.storage import LocalFileStorage
    from edu_doc_agent.llm import get_chat_model
    from edu_doc_agent.orchestration.regulations import retrieval_tools

    return GraphDeps(
        models=models or cache(get_chat_model),
        store=store or InMemoryStore(),
        rules_dir=rules_dir,
        regulations=retrieval_tools(),
        storage=storage or LocalFileStorage(get_settings().storage_dir),
    )
