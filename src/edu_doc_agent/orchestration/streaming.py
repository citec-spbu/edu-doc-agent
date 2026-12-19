"""События одного шага диалога. Задачи LangGraph наследуют общий объект шага."""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import uuid4

from edu_doc_agent.events import (
    MessageKind,
    MessageStartEvent,
    RunEvent,
    StageCode,
    TokenEvent,
    make_stage_event,
)

EventCallback = Callable[[RunEvent], Awaitable[None]]
CancelCheck = Callable[[], Awaitable[None]]


@dataclass
class TurnStream:
    callback: EventCallback | None
    check_cancel: CancelCheck | None
    message: "Message | None" = None
    # Одну группу параллельных проверок считает весь подграф.
    totals: dict[StageCode, int] = field(default_factory=dict)
    completed: dict[StageCode, int] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, event: RunEvent) -> None:
        await check_cancelled()
        if self.callback is not None:
            await self.callback(event)


current_stream: ContextVar[TurnStream | None] = ContextVar("turn_stream", default=None)


def streaming() -> bool:
    stream = current_stream.get()
    return stream is not None and stream.callback is not None


async def check_cancelled() -> None:
    stream = current_stream.get()
    if stream and stream.check_cancel is not None:
        await stream.check_cancel()


async def emit_stage(
    stage: StageCode,
    *,
    label: str | None = None,
    current: int | None = None,
    total: int | None = None,
) -> None:
    stream = current_stream.get()
    if stream:
        async with stream.lock:
            await stream.send(make_stage_event(stage, label=label, current=current, total=total))


async def check_progress(stage: StageCode, label: str, *, done: bool = False) -> None:
    """Начало и до 25 обновлений группы. После восстановления без select итог неизвестен."""
    stream = current_stream.get()
    if not stream:
        return
    async with stream.lock:
        total = stream.totals.get(stage)
        if done:
            if not total:
                return
            count = stream.completed[stage] + 1
            stream.completed[stage] = count
            if count != total and count % ((total + 24) // 25):
                return
        elif stage in stream.completed:
            return
        else:
            stream.completed[stage] = count = 0
        await stream.send(
            make_stage_event(stage, label=label, current=count if total else None, total=total)
        )


def clean(text: str) -> str:
    return text.replace("\x00", "").strip()


class Message:
    """Одна попытка. Старт отложен до первого непустого фрагмента."""

    def __init__(self, kind: MessageKind) -> None:
        self.kind = kind
        self.id = str(uuid4())
        self.parts: list[str] = []
        self.space = ""

    @property
    def text(self) -> str:
        return "".join(self.parts)

    async def append(self, delta: str) -> None:
        delta = self.space + delta.replace("\x00", "")
        if not self.parts:
            delta = delta.lstrip()
        visible = delta.rstrip()
        self.space = delta[len(visible) :]
        if not visible:
            return
        if stream := current_stream.get():
            if not self.parts:
                await stream.send(MessageStartEvent(message_id=self.id, kind=self.kind))
                stream.message = self
            await stream.send(TokenEvent(message_id=self.id, delta=visible))
        self.parts.append(visible)


async def ready(kind: MessageKind, text: str) -> str:
    message = Message(kind)
    await message.append(text)
    return message.text
