"""Детерминированная подмена бизнес-логики за реальной ARQ/Runner границей."""

from collections.abc import Awaitable, Callable
from inspect import Parameter, signature
from typing import Any

from pytest import MonkeyPatch


def install_session_logic(
    monkeypatch: MonkeyPatch,
    tasks: Any,
    logic: Callable[..., Awaitable[Any]],
) -> None:
    """Подменяет построение графового адаптера, сохраняя реальный Runner и DAO."""

    class Adapter:
        def __init__(self, **_: Any) -> None:
            pass

        async def __call__(
            self,
            session_id: str,
            *,
            is_resume: bool = False,
            resume_seq: int = 0,
        ) -> Any:
            parameters = signature(logic).parameters
            accepts_context = any(
                parameter.kind == Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
            context = {"is_resume": is_resume, "resume_seq": resume_seq}
            kwargs = {
                key: value
                for key, value in context.items()
                if key in parameters or (accepts_context and is_resume)
            }
            return await logic(session_id, **kwargs)

    monkeypatch.setattr(tasks, "GraphSessionAdapter", Adapter)
