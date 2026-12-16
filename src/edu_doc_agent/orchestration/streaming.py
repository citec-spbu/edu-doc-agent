"""Контекст потоковой передачи прогресса и токенов внутри графа."""

from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage

from edu_doc_agent.events import (
    RunEvent,
    StageCode,
    TokenEvent,
    make_stage_event,
)

EventCallback = Callable[[RunEvent], Awaitable[None]]
CancelCheck = Callable[[], Awaitable[None]]


@dataclass
class CheckProgress:
    """Счётчик прогресса для параллельных веток подграфа проверки."""

    total: int
    completed: int = 0


event_callback: ContextVar[EventCallback | None] = ContextVar("graph_event_callback", default=None)
cancel_check: ContextVar[CancelCheck | None] = ContextVar("graph_cancel_check", default=None)
check_progress: ContextVar[CheckProgress | None] = ContextVar("graph_check_progress", default=None)


async def emit_event(event: RunEvent) -> None:
    """Отправляет событие, если в текущем контексте задан callback."""
    cb = event_callback.get()
    if cb is not None:
        await cb(event)


async def emit_stage(
    stage: StageCode,
    *,
    label: str | None = None,
    current: int | None = None,
    total: int | None = None,
) -> None:
    """Отправляет событие смены этапа."""
    await emit_event(make_stage_event(stage, label=label, current=current, total=total))


async def emit_token(delta: str) -> None:
    """Отправляет потоковый фрагмент итогового ответа."""
    if delta:
        await emit_event(TokenEvent(delta=delta))


async def check_cancelled() -> None:
    """Проверяет отмену запуска, если в контексте передан check_cancel."""
    checker = cancel_check.get()
    if checker is not None:
        await checker()


def _chunk_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


async def stream_text(model: BaseChatModel, messages: Sequence[BaseMessage]) -> str:
    """Стримит текстовый ответ модели по токенам с проверкой отмены на каждом чанке."""
    parts: list[str] = []
    async for chunk in model.astream(messages):
        await check_cancelled()
        delta = _chunk_text(chunk.content)
        if delta:
            parts.append(delta)
            await emit_token(delta)
    return "".join(parts)
