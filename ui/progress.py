"""One short-lived SSE reader owned by a single Streamlit browser session."""

import asyncio
from contextlib import aclosing, suppress
from datetime import datetime
from threading import Lock, Thread
from time import monotonic

from edu_doc_agent.events import StageEvent, TerminalEvent

if __package__:
    from .api_client import APIClient, APIError
else:
    from api_client import APIClient, APIError

IDLE_SECONDS = 30
MAX_BACKOFF = 8.0
type RunVersion = tuple[str, datetime | None]


class Subscription:
    def __init__(self, api: APIClient, key: tuple[str, str], version: RunVersion | None = None):
        self.key = key
        self.version = version
        self._lock = Lock()
        self._deadline = 0.0
        self._closed = False
        self._task: asyncio.Task | None = None
        self._stage: StageEvent | None = None
        self._terminal = False
        self._thread = Thread(target=self._run, args=(api,), daemon=True)

    def start(self) -> None:
        """Safe to retry after any rerun, including one interrupted just after storage."""
        with self._lock:
            if self._closed or self._thread.ident is not None:
                return
            self._deadline = monotonic() + IDLE_SECONDS
            self._thread.start()

    def close(self) -> None:
        """Cancel even a blocked read without joining the thread on the UI path."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._task is not None:
                self._task.get_loop().call_soon_threadsafe(self._task.cancel)

    def poll(self) -> tuple[StageEvent | None, bool]:
        """Read the latest stage and consume the one-shot snapshot request."""
        with self._lock:
            self._deadline = monotonic() + IDLE_SECONDS
            terminal, self._terminal = self._terminal, False
            if terminal:
                self._closed = True
            return self._stage, terminal

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def _check_activity(self) -> None:
        # Bound shutdown even if the cross-thread wakeup is delayed.
        with self._lock:
            if self._task is None:
                return
            if self._closed or monotonic() >= self._deadline:
                self._closed = True
                if not self._task.cancelling():
                    self._task.cancel()
            else:
                asyncio.get_running_loop().call_later(1, self._check_activity)

    def _run(self, api: APIClient) -> None:
        with suppress(asyncio.CancelledError):
            asyncio.run(self._listen(api))

    async def _read(self, api: APIClient) -> bool:
        """Return True only after a terminal event and connection cleanup."""
        async with aclosing(api.run_events(*self.key)) as events:
            async for event in events:
                if isinstance(event, TerminalEvent):
                    return True
                with self._lock:
                    if self._closed:
                        raise asyncio.CancelledError
                    self._stage = event
        return False

    async def _listen(self, api: APIClient) -> None:
        with self._lock:
            if self._closed:
                return
            self._task = asyncio.current_task()
        asyncio.get_running_loop().call_soon(self._check_activity)
        delay = 0.5
        try:
            while True:
                started = monotonic()
                try:
                    if await self._read(api):
                        with self._lock:
                            self._terminal = True
                            self._stage = None
                        return
                except APIError as exc:
                    if exc.status is not None and exc.status < 500 and exc.status not in (408, 429):
                        return
                # A replay followed by EOF is still a broken connection.
                with self._lock:
                    self._stage = None
                if monotonic() - started >= MAX_BACKOFF:
                    delay = 0.5
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_BACKOFF)
        finally:
            with self._lock:
                self._task = None


def follow(
    previous: Subscription | None,
    api: APIClient,
    key: tuple[str, str] | None,
    version: RunVersion | None = None,
) -> Subscription | None:
    """Reconcile on the UI thread. Store the result before calling start()."""
    if previous is not None and not previous.closed:
        if previous.key == key:
            return previous
        previous.close()
    return Subscription(api, key, version) if key else None
