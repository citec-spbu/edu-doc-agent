"""Контекст потоковой передачи прогресса и токенов внутри графа."""

import re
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

_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


class JsonStringFieldStreamer:
    """Инкрементально извлекает дельты строкового поля из JSON-аргументов tool_call_chunks."""

    def __init__(self, field_name: str) -> None:
        self._pattern = re.compile(rf'"{re.escape(field_name)}"\s*:\s*"')
        self._buf = ""
        self._pos = 0
        self._started = False
        self._done = False
        self.emitted = False

    def feed(self, chunk: str) -> str:
        if self._done or not chunk:
            return ""
        self._buf += chunk
        if not self._started:
            match = self._pattern.search(self._buf)
            if match is None:
                return ""
            self._started = True
            self._pos = match.end()

        out: list[str] = []
        n = len(self._buf)
        while self._pos < n:
            ch = self._buf[self._pos]
            if ch == '"':
                self._done = True
                self._pos += 1
                break
            if ch == "\\":
                if self._pos + 1 >= n:
                    break  # ждём следующий чанк
                nxt = self._buf[self._pos + 1]
                if nxt == "u":
                    if self._pos + 6 > n:
                        break  # ждём оставшиеся hex-цифры
                    hex_part = self._buf[self._pos + 2 : self._pos + 6]
                    try:
                        out.append(chr(int(hex_part, 16)))
                    except ValueError:
                        out.append(self._buf[self._pos : self._pos + 6])
                    self._pos += 6
                else:
                    out.append(_ESCAPES.get(nxt, nxt))
                    self._pos += 2
            else:
                out.append(ch)
                self._pos += 1

        delta = "".join(out)
        if delta:
            self.emitted = True
        return delta


@dataclass
class CheckProgress:
    """Счётчик прогресса для параллельных веток подграфа проверки."""

    total: int = 0
    completed: int = 0

    def reset(self, total: int) -> None:
        self.total = total
        self.completed = 0

    def increment(self) -> tuple[int, int]:
        self.completed += 1
        return self.completed, self.total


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
