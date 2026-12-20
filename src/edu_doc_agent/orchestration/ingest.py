"""Парсер + извлечение (ADR-0003, шаг 2): файл сессии → данные документа в хранилище.

Файл читается из FileStorage по `storage_key` из Documents API. Тип документа определяется по
титулу, затем данные извлекает модуль `extraction/` (ADR-0002): РПД и РПП, учебный план (DOCX
или XLSX), общая характеристика, ЦКМВ, матрица компетенций (XLSX). Парсинг и извлечение
синхронные и тяжёлые, поэтому идут в отдельном потоке.
"""

import logging
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from edu_doc_agent.async_work import run_in_thread
from edu_doc_agent.dao.storage import FileStorage
from edu_doc_agent.extraction.characteristic import extract_characteristic
from edu_doc_agent.extraction.ckmv import extract_ckmv
from edu_doc_agent.extraction.curriculum import extract_plan
from edu_doc_agent.extraction.llm_extract import normalize
from edu_doc_agent.extraction.matrix import extract_matrix
from edu_doc_agent.extraction.rpd import extract_rpd
from edu_doc_agent.llm import LLMClient
from edu_doc_agent.orchestration.state import InputFile
from edu_doc_agent.orchestration.stores import StoredDocument
from edu_doc_agent.parsing import parse_document

logger = logging.getLogger(__name__)

_TITLE_LINES = 40
# признаки типа в титуле, по порядку проверки; пробелы убраны («р а б о ч а я»)
_TITLE_MARKS = (
    ("rpd", "рабочаяпрограмма"),
    ("characteristic", "общаяхарактеристика"),
    ("ckmv", "профессиональныхролей"),
    ("plan", "учебныйплан"),
)


class UnknownDocumentError(ValueError):
    """Тип документа не удалось определить или он не поддерживается."""


def ingest_error(filename: str, error: Exception) -> str:
    """В протоколе показываем лишь известные причины, без путей и ошибок библиотек."""
    reasons = (
        "нет хранилища файлов",
        "файл повреждён или не читается",
        "из XLSX поддерживаются матрица компетенций и учебный план",
        "не удалось определить тип документа по титулу",
    )
    if str(error) in {f"{filename}: {reason}" for reason in reasons}:
        return str(error)
    return f"{filename}: не удалось прочитать файл"


class DocumentIngestor(Protocol):
    async def ingest(self, session_id: str, file: InputFile) -> StoredDocument: ...


def detect_doc_type(markdown: str) -> str | None:
    title = normalize("\n".join(markdown.splitlines()[:_TITLE_LINES])).replace(" ", "")
    for doc_type, mark in _TITLE_MARKS:
        if mark in title:
            return doc_type
    return None


def _readable[T](name: str, read: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Чтение файла парсером. Битый файл (не ZIP, повреждённый PDF) — ошибка документа, а не
    запуска: иначе каждый следующий запуск сессии падал бы на нём же."""
    try:
        return read(*args, **kwargs)
    except UnknownDocumentError:
        raise
    except Exception as error:
        logger.warning("не удалось разобрать %s: %r", name, error)
        raise UnknownDocumentError(f"{name}: файл повреждён или не читается") from error


class ExtractionIngestor:
    """Извлечение модулем `extraction/`; `llm` добавляет смысловые поля РПД (ADR-0002)."""

    def __init__(self, storage: FileStorage | None, llm: LLMClient | None = None) -> None:
        self.storage = storage
        self.llm = llm

    async def ingest(self, session_id: str, file: InputFile) -> StoredDocument:
        if self.storage is None:
            raise ValueError(f"{file['filename']}: нет хранилища файлов")
        content = await self.storage.read(file["storage_key"])
        return await run_in_thread(self._ingest, session_id, file, content)

    def _ingest(self, session_id: str, file: InputFile, content: bytes) -> StoredDocument:
        name = file["filename"]
        suffix = Path(name).suffix.lower()
        # парсеры читают файл с диска; имя — для сообщений парсера, длинное не уместится
        local = name if "/" not in name and len(name.encode()) <= 200 else f"document{suffix}"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / local
            path.write_bytes(content)
            doc_type, data, text = self._extract(path, name, suffix)
        return StoredDocument(
            file["document_id"],
            session_id,
            doc_type,
            data,
            name,
            text,
            storage_key=file["storage_key"],
        )

    def _extract(self, path: Path, file: str, suffix: str):
        if suffix == ".xlsx":  # матрица компетенций или учебный план
            matrix = _readable(file, extract_matrix, path, file=file)
            if matrix.rows:
                return "matrix", matrix, ""
            parsed = _readable(file, parse_document, path)
            plan = extract_plan(parsed, file=file)  # геометрия и координаты ячеек XLSX
            if not plan.entries:
                raise UnknownDocumentError(
                    f"{file}: из XLSX поддерживаются матрица компетенций и учебный план"
                )
            return "plan", plan, parsed.to_markdown()
        # Markdown — уже разобранный документ (так хранятся тестовые документы)
        parsed = None if suffix == ".md" else _readable(file, parse_document, path)
        text = parsed.to_markdown() if parsed else path.read_text(encoding="utf-8")
        doc_type = detect_doc_type(text)
        if doc_type == "rpd":
            data = extract_rpd(parsed or text, file=file, llm=self.llm)
        elif doc_type == "characteristic":
            data = extract_characteristic(text, file=file)
        elif doc_type == "ckmv":
            data = extract_ckmv(text, file=file)
        elif doc_type == "plan":
            data = extract_plan(text, file=file)
        else:
            raise UnknownDocumentError(f"{file}: не удалось определить тип документа по титулу")
        return doc_type, data, text
