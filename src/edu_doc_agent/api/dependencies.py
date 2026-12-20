from arq.connections import ArqRedis
from fastapi import Request
from redis.asyncio import Redis

from edu_doc_agent.config import get_settings
from edu_doc_agent.dao import DocumentDAO, FileStorage, LocalFileStorage, MessageDAO, SessionRunDAO


def get_arq_pool(request: Request) -> ArqRedis:
    """Пул подключений к Redis (ARQ), инициализируется в lifespan (main.py)."""
    return request.app.state.redis_pool


def get_session_run_dao() -> SessionRunDAO:
    """DAO для Session и Run. В тестах подменяется через app.dependency_overrides."""
    return SessionRunDAO()


def get_file_storage() -> FileStorage:
    """Файловое хранилище. В тестах подменяется через app.dependency_overrides."""
    return LocalFileStorage(get_settings().storage_dir)


def get_document_dao() -> DocumentDAO:
    """DAO для Document. В тестах подменяется через app.dependency_overrides."""
    return DocumentDAO()


def get_message_dao() -> MessageDAO:
    """DAO для Message. В тестах подменяется через app.dependency_overrides."""
    return MessageDAO()


def get_pubsub_redis(request: Request) -> Redis | None:
    """Отдельный клиент redis.asyncio для SSE-подписок Pub/Sub."""
    return getattr(request.app.state, "pubsub_redis", None)
