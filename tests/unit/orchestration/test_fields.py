"""Каждое поле данных документа, которое может править изменение, названо по-русски."""

import inspect
import typing

from pydantic import BaseModel

from edu_doc_agent.extraction import characteristic, ckmv, curriculum, matrix, models
from edu_doc_agent.orchestration.fields import FIELD_TITLES

# служебные поля: источник значения, вид документа, сырой результат извлечения
_INTERNAL = {
    *("source", "sources", "file", "line", "end_line", "quote"),
    *("doc_kind", "llm", "warnings"),
}


def _fields(model: type[BaseModel], seen: set[type]) -> set[str]:
    if model in seen:
        return set()
    seen.add(model)
    names = set()
    for name, field in model.model_fields.items():
        if name in _INTERNAL or name.endswith("_raw"):
            continue
        names.add(name)
        for arg in typing.get_args(field.annotation) or (field.annotation,):
            for t in typing.get_args(arg) or (arg,):
                if inspect.isclass(t) and issubclass(t, BaseModel):
                    names |= _fields(t, seen)
    return names


def test_every_document_field_has_a_title() -> None:
    roots = [
        models.RPDExtraction,
        curriculum.CurriculumPlan,
        characteristic.ProgramCharacteristic,
        ckmv.CkmvDocument,
        matrix.CompetenceMatrix,
    ]
    seen: set[type] = set()
    names = set().union(*(_fields(r, seen) for r in roots))
    assert sorted(n for n in names if n not in FIELD_TITLES) == []
