"""Single-attempt HTTP operations against the public API."""

import os
import re
from collections.abc import AsyncIterator, Iterable
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter, ValidationError

from edu_doc_agent.events import RunEvent, StageEvent, TerminalEvent

if __package__:
    from .models import DiffRow, Document, Message, Run, SessionList, SessionMetadata, Snapshot
else:
    from models import DiffRow, Document, Message, Run, SessionList, SessionMetadata, Snapshot


SESSIONS_PATH = "/api/v1/sessions"
_EVENT = TypeAdapter(RunEvent)
_MAX_FRAME = 64 * 1024


async def _frames(response: httpx.Response) -> AsyncIterator[bytes]:
    """Split UTF-8 SSE on blank lines, bounding even unterminated frames."""
    frame = bytearray()
    after_cr = False
    in_line = False
    async for chunk in response.aiter_bytes():
        if after_cr:
            chunk = chunk.removeprefix(b"\n")
        after_cr = chunk.endswith(b"\r")
        parts = re.split(rb"\r\n?|\n", chunk)
        for index, part in enumerate(parts):
            if part:
                in_line = True
            if len(frame) <= _MAX_FRAME:
                frame.extend(part[: _MAX_FRAME + 1 - len(frame)])
            if index == len(parts) - 1:
                break
            if not in_line:
                if frame and len(frame) <= _MAX_FRAME:
                    yield bytes(frame)
                frame.clear()
            elif len(frame) <= _MAX_FRAME:
                frame.append(10)
            in_line = False


def _decode_frame(frame: bytes) -> tuple[tuple[int, ...] | None, RunEvent] | None:
    name = event_id = ""
    data = []
    for line in frame.decode("utf-8-sig").split("\n"):
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            name = value
        elif field == "data":
            data.append(value)
        elif field == "id":
            event_id = value
    if not name or not data:
        return None
    event = _EVENT.validate_json("\n".join(data), strict=True)
    if event.type != name:
        return None
    if event_id and not re.fullmatch(r"[0-9]+(?::[0-9]+){3}", event_id):
        return None
    cursor = tuple(map(int, event_id.split(":"))) if event_id else None
    return cursor, event


async def _progress(response: httpx.Response) -> AsyncIterator[StageEvent | TerminalEvent | None]:
    cursor = None
    snapshot_stage = False
    async for frame in _frames(response):
        try:
            decoded = _decode_frame(frame)
        except ValueError:
            continue
        if decoded is None:
            continue
        event_id, event = decoded
        # Only the last frame of a snapshot has an ID. A token can carry
        # that watermark even though its text never enters the UI.
        if event_id is not None:
            if cursor is not None and event_id <= cursor:
                continue
            replaced = cursor is not None and event_id[:3] != cursor[:3]
            cursor = event_id
            if replaced and not snapshot_stage and event.type in ("message_start", "token"):
                yield None
            snapshot_stage = False
        if isinstance(event, StageEvent):
            snapshot_stage = event_id is None
            yield event
        elif isinstance(event, TerminalEvent):
            yield event
            return


class APIError(Exception):
    """Safe message suitable for display; never includes response internals."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


ERRORS = {
    400: "Некорректные параметры или пустой файл.",
    404: "Сессия, документ или запуск не найдены.",
    409: "В сессии уже есть активный запуск; операция запрещена.",
    413: "Файл превышает лимит backend.",
    415: "Формат не поддерживается. Используйте DOCX, XLSX или PDF.",
    422: "API отклонил параметры запроса. Проверьте идентификаторы и файл.",
    500: "Внутренняя ошибка API.",
    503: "Сервис временно недоступен или операция не подтверждена.",
}


class APIClient:
    def __init__(self, base_url: str | None = None):
        self.base_url = (base_url or os.environ.get("API_URL", "http://localhost:8000")).rstrip("/")

    def _path(self, session_id: str, *parts: str) -> str:
        def segment(value: str) -> str:
            return quote(value, safe="") if value not in {".", ".."} else "%2E" * len(value)

        return SESSIONS_PATH + "/" + "/".join(segment(p) for p in (session_id, *parts))

    def _request(self, method: str, path: str, expected: int = 200, **kwargs) -> httpx.Response:
        try:
            with httpx.Client(timeout=httpx.Timeout(30.0, connect=3.0)) as client:
                response = client.request(method, self.base_url + path, **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            raise APIError("Не удалось получить ответ API. Проверьте соединение.") from exc
        if response.status_code != expected:
            raise APIError(
                ERRORS.get(response.status_code, "Неожиданный ответ API."), response.status_code
            )
        return response

    @staticmethod
    def _decode(response: httpx.Response, model):
        try:
            return TypeAdapter(model).validate_json(response.content)
        except (ValidationError, ValueError) as exc:
            raise APIError("API вернул ответ неизвестного формата.") from exc

    def health(self) -> None:
        self._request("GET", "/health")

    def sessions(
        self, status: str = "all", *, known_ids: Iterable[str] = ()
    ) -> list[SessionMetadata]:
        """List sessions and confirm known IDs omitted by offset pagination.

        A changing list can shift rows between page requests. Confirm omissions
        individually so a still-existing session is not mistaken for deletion.
        A failed confirmation raises APIError and lets callers retain their
        last-known state.
        """
        sessions: dict[str, SessionMetadata] = {}
        limit = 200
        offset = 0
        while True:
            response = self._request(
                "GET", SESSIONS_PATH, params={"status": status, "limit": limit, "offset": offset}
            )
            page = self._decode(response, SessionList).items
            for session in page:
                sessions.setdefault(session.session_id, session)
            if len(page) < limit:
                break
            offset += len(page)

        for session_id in set(known_ids) - sessions.keys():
            snapshot = self.snapshot(session_id)
            if snapshot is not None:
                sessions[session_id] = snapshot
        return list(sessions.values())

    def create_session(self, title: str, description: str) -> SessionMetadata:
        response = self._request(
            "POST", SESSIONS_PATH, 201, json={"title": title, "description": description or None}
        )
        return self._decode(response, SessionMetadata)

    def update_session(
        self,
        session_id: str,
        title: str | None = None,
        description: str | None = None,
        pinned: bool | None = None,
    ) -> SessionMetadata:
        body = {}
        if title is not None:
            body["title"] = title
            body["description"] = description or None
        if pinned is not None:
            body["pinned"] = pinned
        response = self._request(
            "PATCH",
            self._path(session_id),
            json=body,
        )
        return self._decode(response, SessionMetadata)

    def update_pin(self, session_id: str, pinned: bool) -> SessionMetadata:
        return self.update_session(session_id, pinned=pinned)

    def archive_session(self, session_id: str) -> SessionMetadata:
        response = self._request("POST", self._path(session_id, "archive"))
        return self._decode(response, SessionMetadata)

    def restore_session(self, session_id: str) -> SessionMetadata:
        response = self._request("POST", self._path(session_id, "restore"))
        return self._decode(response, SessionMetadata)

    def delete_session(self, session_id: str) -> None:
        self._request("DELETE", self._path(session_id), 204)

    def create_message(
        self, session_id: str, message_id: str, content: str, attachments: list[dict]
    ) -> Message:
        response = self._request(
            "POST",
            self._path(session_id, "messages"),
            201,
            json={"message_id": message_id, "content": content, "attachments": attachments},
        )
        return self._decode(response, Message)

    def update_message_attachments(
        self, session_id: str, message_id: str, attachments: list[dict]
    ) -> Message:
        response = self._request(
            "PATCH",
            self._path(session_id, "messages", message_id, "attachments"),
            json={"attachments": attachments},
        )
        return self._decode(response, Message)

    def upload_message_document(
        self,
        session_id: str,
        message_id: str,
        upload_id: str,
        filename: str,
        content: bytes,
        content_type: str,
        doc_type: str = "",
    ) -> Document:
        safe_name = PurePosixPath(filename.replace("\\", "/")).name
        response = self._request(
            "POST",
            self._path(session_id, "documents"),
            201,
            files={"file": (safe_name, content, content_type)},
            data={
                "message_id": message_id,
                "upload_id": upload_id,
                **({"doc_type": doc_type} if doc_type else {}),
            },
        )
        return self._decode(response, Document)

    def documents(self, session_id: str) -> list[Document]:
        return self._documents(self._path(session_id, "documents"))

    def versions(self, session_id: str, doc_id: str) -> list[Document]:
        return self._documents(self._path(session_id, "documents", doc_id, "versions"))

    def diff(self, session_id: str, left: str, right: str) -> list[DiffRow]:
        path = self._path(session_id, "documents", left, "diff", right)
        return self._decode(self._request("GET", path), list[DiffRow])

    def _documents(self, path: str) -> list[Document]:
        result = self._decode(self._request("GET", path), dict[str, list[Document]])
        if "items" not in result:
            raise APIError("API вернул ответ неизвестного формата.")
        return result["items"]

    def upload(
        self, session_id: str, filename: str, content: bytes, content_type: str, doc_type: str = ""
    ) -> Document:
        response = self._request(
            "POST",
            self._path(session_id, "documents"),
            201,
            files={"file": (filename, content, content_type)},
            data={"doc_type": doc_type} if doc_type else {},
        )
        return self._decode(response, Document)

    def download(self, session_id: str, doc_id: str) -> bytes:
        return self._request("GET", self._path(session_id, "documents", doc_id)).content

    def delete(self, session_id: str, doc_id: str) -> None:
        self._request("DELETE", self._path(session_id, "documents", doc_id), 204)

    def process(
        self,
        session_id: str,
        message: str = "",
        action: str | None = None,
        message_id: str | None = None,
    ) -> Run:
        body = ({"message_id": message_id} if message_id else {"message": message}) | (
            {"action": action} if action else {}
        )
        response = self._request("POST", self._path(session_id, "process"), 202, json=body)
        return self._decode(response, Run)

    def reply(self, session_id: str, run_id: str, question_id: str, answer: str) -> Run:
        response = self._request(
            "POST",
            self._path(session_id, "runs", run_id, "reply"),
            202,
            json={"question_id": question_id, "answer": answer},
        )
        return self._decode(response, Run)

    def cancel(self, session_id: str, run_id: str) -> Run:
        return self._decode(
            self._request("POST", self._path(session_id, "runs", run_id, "cancel")), Run
        )

    def snapshot(self, session_id: str) -> Snapshot | None:
        """Состояние сессии; None, если она отсутствует на сервере."""
        try:
            response = self._request("GET", self._path(session_id))
        except APIError as exc:
            if exc.status == 404:
                return None
            raise
        return self._decode(response, Snapshot)

    def status(self, session_id: str, run_id: str) -> Run:
        return self._decode(self._request("GET", self._path(session_id, "runs", run_id)), Run)

    async def run_events(
        self, session_id: str, run_id: str
    ) -> AsyncIterator[StageEvent | TerminalEvent | None]:
        """One connection. The server replays its snapshot without Last-Event-ID."""
        url = self.base_url + self._path(session_id, "runs", run_id, "events")
        # The server sends a keep-alive every 15 seconds.
        try:
            async with (
                httpx.AsyncClient(timeout=httpx.Timeout(25, connect=3)) as client,
                client.stream("GET", url, headers={"Accept": "text/event-stream"}) as response,
            ):
                media_type = response.headers.get("content-type", "").partition(";")[0]
                if response.status_code != 200 or media_type.strip().lower() != "text/event-stream":
                    raise APIError("Поток событий недоступен.", response.status_code)
                async for event in _progress(response):
                    yield event
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError) as exc:
            raise APIError("Поток событий прерван.") from exc
