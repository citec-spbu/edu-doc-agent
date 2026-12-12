"""Ожидание уже начатых синхронных операций при остановке графа."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

_operations: ContextVar[set[asyncio.Task[Any]] | None] = ContextVar(
    "graph_thread_operations", default=None
)


@asynccontextmanager
async def drain_thread_operations() -> AsyncIterator[None]:
    operations: set[asyncio.Task[Any]] = set()
    token = _operations.set(operations)
    try:
        yield
    finally:
        _operations.reset(token)
        if operations:
            pending = asyncio.gather(*operations, return_exceptions=True)
            cancelled = False
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError


async def run_in_thread[**P, T](operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    operations = _operations.get()
    if operations is None:
        return await asyncio.to_thread(operation, *args, **kwargs)
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    operations.add(task)

    def discard(done: asyncio.Task[T]) -> None:
        operations.discard(done)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(discard)
    return await asyncio.shield(task)
