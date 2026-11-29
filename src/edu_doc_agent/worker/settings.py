"""
Конфигурация среды выполнения для ARQ-воркера.

Этот файл является точкой входа для CLI-утилиты arq. Здесь регистрируются
все фоновые задачи, настраивается подключение к Redis и определяются
глобальные параметры выполнения.
"""

import asyncio
import logging
from contextlib import AsyncExitStack
from typing import Any

from arq import cron
from arq.connections import RedisSettings

from edu_doc_agent.config import get_settings
from edu_doc_agent.dao import DocumentDAO, LocalFileStorage, MessageDAO, SessionRunDAO
from edu_doc_agent.orchestration.deps import default_deps
from edu_doc_agent.orchestration.session import postgres_graph
from edu_doc_agent.worker.tasks import process_session_task, reconcile_stale_runs_task

JOB_TIMEOUT = 600
MAX_TRIES = 3

logger = logging.getLogger(__name__)
settings = get_settings()


async def startup(ctx: dict[str, Any]) -> None:
    """Хук, который выполняется один раз при старте процесса воркера."""
    current_settings = get_settings()

    logging.basicConfig(
        level=current_settings.log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    storage = LocalFileStorage(current_settings.storage_dir)
    ctx["dao"] = SessionRunDAO()
    ctx["document_dao"] = DocumentDAO()
    ctx["message_dao"] = MessageDAO()
    ctx["storage"] = storage
    ctx["max_tries"] = MAX_TRIES
    ctx["heartbeat_interval"] = current_settings.run_heartbeat_interval_seconds
    ctx["stale_running_seconds"] = current_settings.run_stale_running_seconds
    ctx["stale_queued_seconds"] = current_settings.run_stale_queued_seconds
    ctx["max_reconcile_attempts"] = current_settings.run_max_reconcile_attempts

    exit_stack = AsyncExitStack()
    ctx["exit_stack"] = exit_stack
    try:
        ctx["graph"] = await exit_stack.enter_async_context(
            postgres_graph(
                deps=lambda store: default_deps(store, storage=storage),
                setup=True,
            )
        )
    except BaseException:
        await exit_stack.aclose()
        raise

    logger.info("Worker is starting up. Connected to Redis and LangGraph PostgreSQL store.")


async def shutdown(ctx: dict[str, Any]) -> None:
    """Хук, который выполняется при корректном завершении процесса воркера."""
    logger.info("Worker is shutting down...")
    exit_stack: AsyncExitStack | None = ctx.pop("exit_stack", None)
    if exit_stack is not None:
        await exit_stack.aclose()


async def job_start(ctx: dict[str, Any]) -> None:
    """Запоминает срок job до запуска ARQ wait_for, не создавая отдельного таймера."""
    ctx["job_deadline"] = asyncio.get_running_loop().time() + WorkerSettings.job_timeout


class WorkerSettings:
    """
    Класс конфигурации, который ищет библиотека arq при запуске.
    """

    redis_settings: RedisSettings = settings.arq_redis_settings

    # Функции, которые разрешено выполнять
    functions = [process_session_task]
    cron_jobs = [
        # Постановка при старте не является барьером перед обычными задачами.
        cron(reconcile_stale_runs_task, second=0, run_at_startup=True, timeout=30),
    ]

    on_startup = startup
    on_shutdown = shutdown
    on_job_start = job_start

    # Глобальные архитектурные ограничения
    job_timeout = JOB_TIMEOUT
    max_tries = MAX_TRIES
