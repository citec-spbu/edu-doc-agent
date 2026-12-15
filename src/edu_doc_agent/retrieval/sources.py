"""Ссылки на оригиналы нормативов. Индекс страниц строится при загрузке корпуса."""

import hashlib
import io
import logging
import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode, urlsplit

from pydantic import BaseModel, Field, ValidationError

from edu_doc_agent.retrieval.corpus.models import CorpusDocument, Fragment

logger = logging.getLogger(__name__)
INDEX_NAME = ".source-index.json"
SOURCE_ROUTE = "/api/v1/regulations/source"


class SourceLocation(BaseModel):
    """Метаданные источника; дословный текст остаётся в RegulationHit.text / Requirement.quote."""

    title: str
    source_url: str
    page: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)

    @property
    def label(self) -> str:
        if self.page is None:
            return "Открыть норматив"
        pages = str(self.page)
        if self.page_end is not None and self.page_end != self.page:
            pages += f"–{self.page_end}"
        return f"Открыть норматив (стр. {pages})"


class IndexedClause(BaseModel):
    text_sha256: str
    page: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)


class IndexedDocument(BaseModel):
    doc_id: str
    edition: str
    title: str
    file: str  # относительно каталога нормативов, не произвольный путь из запроса
    sha256: str
    clauses: dict[str, IndexedClause]


class SourceIndex(BaseModel):
    documents: list[IndexedDocument] = Field(default_factory=list)


def normalize_quote(text: str) -> str:
    """Сравнение с текстовым слоем PDF: только пробелы и разметка таблиц."""
    return re.sub(r"\s+|\|", "", re.sub(r"<br\s*/?>", "", text, flags=re.I))


def quote_matches(quote: str, text: str) -> bool:
    needle = normalize_quote(quote)
    return bool(needle) and needle in normalize_quote(text)


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class PageLocator:
    """Уникальное точное совпадение нормализованного текста; страницы PDF с 1."""

    def __init__(self, pages: Sequence[str]) -> None:
        texts = [normalize_quote(page) for page in pages]
        self.starts: list[int] = []
        offset = 0
        for text in texts:
            self.starts.append(offset)
            offset += len(text)
        self.text = "".join(texts)

    def locate(self, quote: str) -> tuple[int | None, int | None]:
        needle = normalize_quote(quote)
        if not needle:
            return None, None
        start = self.text.find(needle)
        if start < 0 or self.text.find(needle, start + 1) >= 0:
            return None, None
        return (
            bisect_right(self.starts, start),
            bisect_right(self.starts, start + len(needle) - 1),
        )


def _safe_pdf(root: Path, relative: str) -> Path | None:
    try:
        root = root.resolve()
        candidate = Path(relative)
        if candidate.is_absolute():
            return None
        path = (root / candidate).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() != ".pdf" or not path.is_file():
            return None
        return path
    except (OSError, ValueError, RuntimeError):
        return None


@lru_cache(maxsize=32)
def _file_digest(path: Path, mtime: int, ctime: int, size: int) -> str:
    # Аргументы stat входят в ключ кэша; изменение файла инвалидирует хеш.
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verified_pdf(root: Path, document: IndexedDocument) -> Path | None:
    path = _safe_pdf(root, document.file)
    if path is None:
        return None
    try:
        stat = path.stat()
        digest = _file_digest(path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        return path if digest == document.sha256 else None
    except OSError:
        return None


@lru_cache(maxsize=8)
def _read_index(path: Path, mtime: int, ctime: int, size: int) -> SourceIndex:
    return SourceIndex.model_validate_json(path.read_bytes())


def _document(root: Path, doc_id: str, edition: str) -> IndexedDocument | None:
    path = root / INDEX_NAME
    try:
        stat = path.stat()
        index = _read_index(path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    except FileNotFoundError:
        return None
    except (OSError, ValidationError):
        logger.warning("Не удалось прочитать индекс источников нормативов", exc_info=True)
        return None
    found = [d for d in index.documents if (d.doc_id, d.edition) == (doc_id, edition)]
    return found[0] if len(found) == 1 else None


def source_pdf(root: Path, doc_id: str, edition: str, sha256: str) -> Path | None:
    document = _document(root, doc_id, edition)
    if document is None or document.sha256 != sha256:
        return None
    return _verified_pdf(root, document)


def locate_source(
    root: Path,
    public_api_url: str,
    doc_id: str,
    edition: str,
    clauses: Sequence[tuple[str, str]],
) -> SourceLocation | None:
    """Ссылка только для точной редакции, текста из БД и неизменённого оригинала."""
    if not clauses:
        return None
    document = _document(root, doc_id, edition)
    if document is None or _verified_pdf(root, document) is None:
        return None
    locations = []
    for clause_id, text in clauses:
        location = document.clauses.get(clause_id)
        if location is None or location.text_sha256 != _text_digest(text):
            return None
        locations.append(location)
    page = page_end = None
    if all(loc.page is not None and loc.page_end is not None for loc in locations):
        page = min(loc.page for loc in locations if loc.page is not None)
        page_end = max(loc.page_end for loc in locations if loc.page_end is not None)
    base = public_api_url.rstrip("/")
    parsed = urlsplit(base)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        return None
    query = urlencode({"doc_id": doc_id, "edition": edition, "sha256": document.sha256})
    url = f"{base}{SOURCE_ROUTE}?{query}"
    if page is not None:
        url += f"#page={page}"
    return SourceLocation(title=document.title, source_url=url, page=page, page_end=page_end)


def _clause_pages(fragments: Sequence[Fragment], page_count: int) -> tuple[int | None, int | None]:
    """Наследованные страницы всего пункта; неполные/некорректные данные не угадываем."""
    if not fragments or any(not f.source_pages for f in fragments):
        return None, None
    pages = [page for f in fragments for page in f.source_pages]
    if not all(1 <= page <= page_count for page in pages):
        return None, None
    return min(pages), max(pages)


def build_source_index(manifest: Path, documents: Sequence[CorpusDocument]) -> SourceIndex:
    """Из тех же PDF и фрагментов, которые загрузчик передаёт в БД (включая overrides)."""
    import pdfplumber
    import yaml

    from edu_doc_agent.retrieval.corpus.build import _sources

    root = manifest.parent.resolve()
    config = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
    paths: dict[str, list[Path]] = defaultdict(list)
    for path, _ in _sources(manifest, config):
        paths[path.name].append(path)
    index = SourceIndex()
    for doc in documents:
        info = doc.document
        candidates = paths[info.source_file]
        if len(candidates) != 1:
            continue
        candidate = candidates[0]
        if not candidate.is_relative_to(root):
            continue
        relative = candidate.relative_to(root).as_posix()
        path = _safe_pdf(root, relative)
        if path is None:
            continue
        try:
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                page_count = len(pdf.pages)
                # Только если есть фрагменты без сохранённого происхождения (например overrides).
                locator = (
                    PageLocator([page.extract_text() or "" for page in pdf.pages])
                    if any(not f.source_pages for f in doc.fragments)
                    else None
                )
        except Exception:
            # Отсутствие предпросмотра не должно мешать загрузке и поиску по корпусу.
            logger.warning("Не удалось индексировать страницы %s", relative, exc_info=True)
            continue
        parts: dict[str, list[Fragment]] = defaultdict(list)
        for fragment in doc.fragments:
            parts[fragment.id].append(fragment)
        clauses = {}
        for clause_id, fragments in parts.items():
            text = "".join(f.text for f in sorted(fragments, key=lambda f: f.part))
            first, last = _clause_pages(fragments, page_count)
            if first is None and locator is not None:
                first, last = locator.locate(text)
            clauses[clause_id] = IndexedClause(
                text_sha256=_text_digest(text), page=first, page_end=last
            )
        index.documents.append(
            IndexedDocument(
                doc_id=info.doc_id,
                edition=info.edition,
                title=info.title,
                file=relative,
                sha256=digest,
                clauses=clauses,
            )
        )
    return index


def write_source_index(manifest: Path, documents: Sequence[CorpusDocument]) -> None:
    index = build_source_index(manifest, documents)
    destination = manifest.parent / INDEX_NAME
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(index.model_dump_json().encode("utf-8"))
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
