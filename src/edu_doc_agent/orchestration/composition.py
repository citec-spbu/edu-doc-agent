"""Проверка текстов агентов и чтение открытых фрагментов ответа репортера."""

from collections.abc import AsyncIterator, Sequence
from contextlib import aclosing
from dataclasses import dataclass

import httpx
import openai
from langchain_core.exceptions import ModelAPIError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from edu_doc_agent.orchestration.draft import internal_names
from edu_doc_agent.orchestration.stores import StoredDocument
from edu_doc_agent.orchestration.streaming import clean
from edu_doc_agent.orchestration.structured import has_service_format
from edu_doc_agent.validation.catalog import Rule


def call_ids(history: Sequence[BaseMessage]) -> list[str]:
    return [
        c["id"] for m in history if isinstance(m, AIMessage) for c in m.tool_calls if c.get("id")
    ]


@dataclass
class ProseGuard:
    rules: list[Rule]
    documents: list[StoredDocument]
    ids: Sequence[str] = ()

    def problems(self, texts: list[str]) -> list[str]:
        cleaned = [clean(t) for t in texts]
        leaked = internal_names(texts, self.rules, self.documents, self.ids)
        if cleaned != texts:
            leaked += internal_names(cleaned, self.rules, self.documents, self.ids)
        if any(has_service_format(t) for t in cleaned):
            leaked.append("служебный формат")
        return leaked


def visible_text(content: object) -> str | None:
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif (
                isinstance(block, dict)
                and block.get("type") in ("text", "output_text")
                and isinstance(block.get("text"), str)
            ):
                parts.append(block["text"])
    return "".join(parts) if parts else None


class StreamUnavailable(Exception):
    pass


async def model_chunks(
    model: BaseChatModel, messages: list[BaseMessage]
) -> AsyncIterator[BaseMessage | None]:
    # Только сбой чтения модели допускает запасной ответ. Ошибки callback не перехватываем.
    try:
        async with aclosing(model.astream(messages)) as chunks:
            async for chunk in chunks:
                yield chunk
    except (
        openai.APIConnectionError,
        openai.InternalServerError,
        ModelAPIError,  # в том числе OpenAIStreamServerError внутри HTTP 200
        httpx.TransportError,
        TimeoutError,
        ConnectionError,
    ):
        yield None  # поток оборван, используем бюджет повторов провайдера
    except openai.APIError:
        raise
    except Exception as error:
        raise StreamUnavailable from error
