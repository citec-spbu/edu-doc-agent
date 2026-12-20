"""Вызов LLM со структурированным ответом и повтором при ответе не по схеме (ADR-0003).

Если ответ не проходит схему Pydantic, тот же вызов повторяется с текстом ошибки,
до `MAX_SCHEMA_RETRIES` раз. Временные ошибки сети повторяет сама модель (`llm/`), сбои
провайдера, которые клиент не повторяет, — `call_provider`.

Модель получает JSON-схему словарём, а проверка по Pydantic идёт здесь: иначе клиент
OpenAI проверяет ответ сам и при ошибке бросает исключение до того, как можно повторить.
"""

import asyncio
import functools
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any

import openai
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage
from pydantic import AfterValidator, BaseModel, ValidationError

logger = logging.getLogger(__name__)

MAX_SCHEMA_RETRIES = 4
PROVIDER_RETRIES = 4  # повторов при временном сбое провайдера
RETRY_DELAY = 1.0  # секунд перед первым повтором, дальше больше
BUSY_FACTOR = (
    5  # «модель занята» (429): ждать в 5 раз дольше — короткие повторы клиента не помогают
)

# Служебный фрагмент может идти после обычного ответа. У JSON ищем начало поля
# объекта, в том числе внутри массива. Сами скобки встречаются в формулах и ссылках.
_SERVICE_FORMAT = re.compile(
    r"</?(?:think|thinking|reasoning|reasoning_content|analysis|tool_calls?|tool_response|"
    r"function_call|tool_result)(?:\s[^<>]*)?/?>"
    r"|<\|(?:im_start|im_end|start|end|channel|message|analysis|assistant|system|tool|"
    r"tool_call|start_header_id|end_header_id)\|>"
    r"|\b(?:AIMessage|ToolMessage)\s*\(\s*(?:content|tool_calls)\s*="
    r"|(?:```|~~~)[ \t]*json\b"
    r'|\{\s*"(?:[^"\\\r\n]|\\.)*"\s*:',
    re.IGNORECASE,
)

_SERVICE_ARRAY_MARKERS = frozenset(
    {
        "assistant",
        "tool_call",
        "tool_calls",
        "tool_call_id",
        "tool_response",
        "tool_result",
        "function_call",
        "aimessage",
        "toolmessage",
    }
)


def _array_has_service_marker(value: list[Any]) -> bool:
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str) and item.casefold() in _SERVICE_ARRAY_MARKERS:
            return True
        if isinstance(item, list):
            stack.extend(item)
    return False


def _has_service_json_array(text: str) -> bool:
    decoder = json.JSONDecoder()
    position = 0
    while (start := text.find("[", position)) != -1:
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            position = start + 1
            continue
        if isinstance(value, list) and _array_has_service_marker(value):
            return True
        position = end
    return False


def has_service_format(text: str) -> bool:
    cleaned = text.replace("\x00", "")
    return _SERVICE_FORMAT.search(cleaned) is not None or _has_service_json_array(cleaned)


def _validate_prose(text: str) -> str:
    if has_service_format(text):
        raise ValueError("служебный формат в тексте для пользователя")
    return text


# Текст модели, который код вставляет в сообщение напрямую, без этапа композиции.
ModelProse = Annotated[str, AfterValidator(_validate_prose)]


class ProviderFinishError(RuntimeError):
    """Провайдер завершил ответ с ошибкой даже на последней попытке."""


async def call_provider[T](call: Callable[[], Awaitable[T]], failed: Callable[[T], bool]) -> T:
    """Вызов LLM с повтором временных сбоев провайдера: ответ с finish_reason «error»,
    ошибка 422 «Provider returned error» (OpenRouter), которую клиент OpenAI не повторяет, и
    429 «модель занята» (DeepInfra), которую клиент повторяет слишком быстро."""
    for attempt in range(PROVIDER_RETRIES + 1):
        last = attempt == PROVIDER_RETRIES
        delay = RETRY_DELAY * (attempt + 1)
        try:
            result = await call()
        except (openai.UnprocessableEntityError, openai.RateLimitError) as error:
            if last:
                raise
            busy = isinstance(error, openai.RateLimitError)
            delay *= BUSY_FACTOR if busy else 1
            logger.warning(
                "сбой провайдера LLM (%s), повтор через %.0f с", error.status_code, delay
            )
        else:
            if not failed(result):
                return result
            if last:
                raise ProviderFinishError("finish_reason=error")
            logger.warning("сбой провайдера LLM в ответе, повтор")
        await asyncio.sleep(delay)
    raise AssertionError("недостижимо")


def decode_json_strings(value: Any) -> Any:
    """Объекты и списки, которые модель передала строкой JSON («"{\"courses\": []}"»)."""
    if isinstance(value, dict):
        return {k: decode_json_strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [decode_json_strings(v) for v in value]
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            return decode_json_strings(json.loads(value))
        except json.JSONDecodeError:
            return value
    return value


class StructuredOutputError(RuntimeError):
    """Ответ LLM не прошёл схему после всех повторов."""


def user_error(error: BaseException) -> str:
    """Причина сбоя LLM для пользователя: без кодов и названий провайдеров. Исходная ошибка —
    в логе."""
    logger.warning("сбой LLM: %r", error)
    if isinstance(error, openai.APITimeoutError | TimeoutError):
        return "модель не ответила вовремя"
    if isinstance(error, openai.RateLimitError):
        return "превышен лимит запросов к модели"
    if isinstance(error, openai.APIError | ProviderFinishError):
        return "модель временно недоступна"
    if isinstance(error, StructuredOutputError):
        return "модель отвечала не по формату"
    if type(error).__name__ == "AgentLimitError":  # agent.py импортирует этот модуль
        # замечания кода к итогу — подсказки модели (пути полей, ID): пользователю — суть,
        # подробности — в логе
        if getattr(error, "problems", None):
            return "результат агента не прошёл проверку данных"
        return "агент не дал ответ за отведённое число шагов"
    return "внутренняя ошибка"


async def invoke_structured[T: BaseModel](
    model: BaseChatModel, schema: type[T], messages: Sequence[BaseMessage]
) -> T:
    runnable = model.with_structured_output(
        schema.model_json_schema(), method="json_schema", include_raw=True
    )
    history = list(messages)
    error: BaseException | None = None
    for _ in range(MAX_SCHEMA_RETRIES + 1):
        result = await call_provider(
            functools.partial(runnable.ainvoke, history),
            lambda r: r["raw"].response_metadata.get("finish_reason") == "error",
        )
        error = result["parsing_error"]
        if result["parsed"] is not None:
            try:
                return schema.model_validate(decode_json_strings(result["parsed"]))
            except ValidationError as invalid:
                error = invalid
        history += [
            result["raw"],
            HumanMessage(f"Ответ не соответствует схеме: {error}. Ответь ещё раз по схеме."),
        ]
    raise StructuredOutputError(
        f"{schema.__name__}: ответ не по схеме после {MAX_SCHEMA_RETRIES + 1} попыток: {error}"
    )
