"""Запись файлов графа с проверкой владения запуском в worker."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from functools import wraps

from edu_doc_agent.dao.storage import FileStorage

write_guard: ContextVar[Callable[[], AbstractAsyncContextManager[bool]] | None] = ContextVar(
    "graph_write_guard", default=None
)


def guard_graph_write[**P, T](
    write: Callable[P, Awaitable[T]],
) -> Callable[P, Awaitable[T]]:
    @wraps(write)
    async def guarded(*args: P.args, **kwargs: P.kwargs) -> T:
        guard = write_guard.get()
        if guard is None:
            return await write(*args, **kwargs)

        async def write_under_lease() -> T:
            async with guard() as authorized:
                if not authorized:
                    raise asyncio.CancelledError
                return await write(*args, **kwargs)

        # A queued Store write can outlive its waiter. Keep the lease lock until it settles.
        operation = asyncio.create_task(write_under_lease())
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            while not operation.done():
                try:
                    await asyncio.shield(operation)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not operation.cancelled():
                operation.exception()
            raise

    return guarded


@guard_graph_write
async def save_output(
    storage: FileStorage, *, session_id: str, doc_id: str, filename: str, content: bytes
) -> str:
    return await storage.save(
        session_id=session_id, doc_id=doc_id, filename=filename, content=content
    )
