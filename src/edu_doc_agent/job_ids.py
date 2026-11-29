"""Общий для API и worker формат идентификаторов задач ARQ."""

from uuid import UUID


def process_session_job_id(
    run_id: UUID | str, *, resume_seq: int = 0, reconcile_attempts: int = 0
) -> str:
    """Возвращает идентификатор, уникальный для пары счётчиков запуска."""
    job_id = str(run_id)
    if resume_seq:
        job_id += f":resume:{resume_seq}"
    if reconcile_attempts:
        job_id += f":reconcile:{reconcile_attempts}"
    return job_id
