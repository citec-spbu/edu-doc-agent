"""
Фоновые задачи для ARQ-воркера.
"""

from typing import Any

from edu_doc_agent.worker.graph_adapter import GraphSessionAdapter
from edu_doc_agent.worker.reconciler import RunReconciler
from edu_doc_agent.worker.runner import SessionRunner


async def process_session_task(
    ctx: dict[str, Any],
    session_id: str,
    run_id: str,
    *,
    expected_reconcile_attempts: int = 0,
    is_resume: bool = False,
    resume_seq: int = 0,
) -> dict[str, str]:
    """Тонкая точка входа ARQ: делегирует управление статусами в SessionRunner."""

    job_try = ctx.get("job_try", 1)
    max_tries = ctx.get("max_tries", 3)

    runner = SessionRunner(
        dao=ctx["dao"],
        heartbeat_interval=ctx.get("heartbeat_interval", 30.0),
        lease_timeout=ctx.get("stale_running_seconds", 120.0),
        workspace_storage=ctx.get("graph_workspace_storage"),
        redis=ctx.get("redis"),
    )
    logic = GraphSessionAdapter(
        graph=ctx["graph"],
        dao=ctx["dao"],
        document_dao=ctx["document_dao"],
        message_dao=ctx["message_dao"],
        storage=ctx["storage"],
        redis=ctx.get("redis"),
    )
    return await runner.execute(
        session_id=session_id,
        run_id=run_id,
        job_try=job_try,
        max_tries=max_tries,
        logic_callable=logic,
        job_deadline=ctx.get("job_deadline"),
        expected_reconcile_attempts=expected_reconcile_attempts,
        is_resume=is_resume,
        resume_seq=resume_seq,
    )


async def reconcile_stale_runs_task(ctx: dict[str, Any]) -> dict[str, int]:
    """Периодическая задача ARQ: восстанавливает зависшие запуски и завершает poison pill."""
    reconciler = RunReconciler(
        dao=ctx["dao"],
        redis=ctx["redis"],
        stale_running_seconds=ctx.get("stale_running_seconds", 120.0),
        stale_queued_seconds=ctx.get("stale_queued_seconds", 120.0),
        max_reconcile_attempts=ctx.get("max_reconcile_attempts", 3),
        queue_name=ctx.get("queue_name"),
        workspace_storage=ctx.get("graph_workspace_storage"),
    )
    report = await reconciler.reconcile()
    return {
        "failed_count": report.failed_count,
        "requeued_count": report.requeued_count,
        "enqueued_count": report.enqueued_count,
        "cancelled_count": report.cancelled_count,
    }
