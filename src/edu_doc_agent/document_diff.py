"""История доступных версий и сравнение содержимого без запуска графа."""

from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from pydantic import BaseModel

from edu_doc_agent.dao.models import Document
from edu_doc_agent.parsing import parse_document, supported_suffixes


def version_history(documents: list[Document], doc_id: UUID) -> list[Document]:
    """Связная компонента внутри упорядоченной выборки DAO одной сессии."""
    links: dict[UUID, set[UUID]] = defaultdict(set)
    visible = [d for d in documents if d.kind in ("input", "corrected_document")]
    if not any(d.id == doc_id for d in visible):
        return []
    for doc in visible:
        parent = doc.derived_from or doc.registration_derived_from
        if parent:
            links[parent].add(doc.id)
            links[doc.id].add(parent)
    seen = set()
    pending = [doc_id]
    while pending:
        current = pending.pop()
        if current not in seen:
            seen.add(current)
            pending.extend(links[current] - seen)
    return [doc for doc in visible if doc.id in seen]


class DiffRow(BaseModel):
    left_number: int | None
    left: str | None
    right_number: int | None
    right: str | None


def document_lines(filename: str, content: bytes) -> list[str]:
    suffix = Path(filename).suffix.lower()
    if suffix not in supported_suffixes():
        raise ValueError("Неподдерживаемый формат")
    with TemporaryDirectory() as directory:
        path = Path(directory) / f"version{suffix}"
        path.write_bytes(content)
        parsed = parse_document(path)
    return parsed.to_markdown().splitlines()


def align_lines(left: list[str], right: list[str]) -> list[DiffRow]:
    rows = []
    matcher = SequenceMatcher(None, left, right)
    for _, i, end_i, j, end_j in matcher.get_opcodes():
        for offset in range(max(end_i - i, end_j - j)):
            a, b = i + offset, j + offset
            rows.append(
                DiffRow(
                    left_number=a + 1 if a < end_i else None,
                    left=left[a] if a < end_i else None,
                    right_number=b + 1 if b < end_j else None,
                    right=right[b] if b < end_j else None,
                )
            )
    return rows
