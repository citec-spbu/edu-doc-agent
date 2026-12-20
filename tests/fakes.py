"""Тестовые двойники для unit-тестов."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from edu_doc_agent.dao import ActiveRunConflictError, Message, ReconciledRun, Run, Session

ACTIVE_STATUSES = {"queued", "running", "waiting_for_input"}


class InMemorySessionRunDAO:
    """Реализация интерфейса SessionRunDAO в памяти, без подключения к PostgreSQL."""

    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.runs: dict[UUID, Run] = {}
        self.messages: list[Message] = []

    async def create_queued_run(
        self,
        session_id: str,
        run_id: UUID | None = None,
        *,
        input_message: str = "",
        action: str | None = None,
    ) -> Run:
        now = datetime.now(UTC)
        self.sessions.setdefault(
            session_id,
            Session(id=session_id, status="active", pinned=False, created_at=now, updated_at=now),
        )
        if any(
            r.session_id == session_id and r.status in ACTIVE_STATUSES for r in self.runs.values()
        ):
            raise ActiveRunConflictError(session_id)

        run = Run(
            id=run_id or uuid4(),
            session_id=session_id,
            status="queued",
            input_message=input_message,
            action=action,
            pending_question=None,
            error_message=None,
            resume_seq=0,
            stream_attempt=0,
            reconcile_attempts=0,
            reconcile_pending=False,
            last_queue_check_at=None,
            created_at=now,
            updated_at=now,
        )
        self.runs[run.id] = run
        if input_message:
            self.messages.append(
                Message(
                    id=uuid4(),
                    session_id=session_id,
                    run_id=run.id,
                    role="user",
                    content=input_message,
                    sequence=0,
                    created_at=now,
                )
            )
        return run

    def _transition(
        self,
        run_id: UUID,
        allowed: tuple[str, ...],
        new_status: str,
        *,
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
        error_message: str | None = None,
    ) -> bool:
        run = self.runs.get(run_id)
        if run is None or run.status not in allowed:
            return False
        if run.cancel_requested_at is not None and new_status != "cancelled":
            return False
        if (
            run.reconcile_attempts != expected_reconcile_attempts
            or run.resume_seq != expected_resume_seq
        ):
            return False
        if run.status != new_status:
            run.updated_at = datetime.now(UTC)
            if new_status == "queued":
                run.last_queue_check_at = None
        run.status = new_status
        if error_message is not None:
            run.error_message = error_message
        if new_status == "running":
            run.last_heartbeat_at = run.updated_at
        return True

    async def mark_failed_if_queued(
        self,
        run_id: UUID,
        *,
        error_message: str | None = None,
    ) -> bool:
        run = self.runs.get(run_id)
        if run is None or run.last_heartbeat_at is not None:
            return False
        return self._transition(
            run_id,
            ("queued",),
            "failed",
            expected_reconcile_attempts=0,
            error_message=error_message,
        )

    async def claim_run_for_execution(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
    ) -> int | None:
        if not self._transition(
            run_id,
            ("queued",),
            "running",
            expected_reconcile_attempts=expected_reconcile_attempts,
            expected_resume_seq=expected_resume_seq,
        ):
            return None
        self.runs[run_id].stream_attempt += 1
        self.runs[run_id].reconcile_pending = False
        return self.runs[run_id].reconcile_attempts

    async def touch_heartbeat(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
    ) -> bool:
        run = self.runs.get(run_id)
        if run is None or run.status != "running":
            return False
        if (
            run.reconcile_attempts != expected_reconcile_attempts
            or run.resume_seq != expected_resume_seq
        ):
            return False
        run.last_heartbeat_at = datetime.now(UTC)
        return True

    async def mark_run_waiting_for_input(
        self,
        run_id: UUID,
        *,
        pending_question: dict[str, Any],
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
    ) -> bool:
        if not self._transition(
            run_id,
            ("running",),
            "waiting_for_input",
            expected_reconcile_attempts=expected_reconcile_attempts,
            expected_resume_seq=expected_resume_seq,
        ):
            return False
        self.runs[run_id].pending_question = {**pending_question, "question_id": str(uuid4())}
        return True

    async def mark_run_completed(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
        reply: str | None = None,
        files: Sequence[Any] = (),
    ) -> bool:
        if not self._transition(
            run_id,
            ("running",),
            "completed",
            expected_reconcile_attempts=expected_reconcile_attempts,
            expected_resume_seq=expected_resume_seq,
        ):
            return False
        run = self.runs[run_id]
        run.pending_question = None
        if reply is not None:
            self.messages.append(
                Message(
                    id=uuid4(),
                    session_id=run.session_id,
                    run_id=run_id,
                    role="assistant",
                    content=reply,
                    sequence=run.resume_seq,
                    created_at=datetime.now(UTC),
                )
            )
        return True

    async def mark_run_failed(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
        error_message: str | None = None,
    ) -> bool:
        return self._transition(
            run_id,
            ("running",),
            "failed",
            expected_reconcile_attempts=expected_reconcile_attempts,
            expected_resume_seq=expected_resume_seq,
            error_message=error_message,
        )

    async def requeue_running_run(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int = 0,
        expected_resume_seq: int = 0,
    ) -> bool:
        return self._transition(
            run_id,
            ("running",),
            "queued",
            expected_reconcile_attempts=expected_reconcile_attempts,
            expected_resume_seq=expected_resume_seq,
        )

    async def get_terminal_runs(self, run_ids: Sequence[UUID]) -> list[Run]:
        return [
            self.runs[run_id]
            for run_id in run_ids
            if self.runs[run_id].status not in ("queued", "running")
        ]

    async def get_run(self, session_id: str, run_id: UUID) -> Run | None:
        run = self.runs.get(run_id)
        return run if run is not None and run.session_id == session_id else None

    async def cancel_run(self, session_id: str, run_id: UUID) -> Run | None:
        run = await self.get_run(session_id, run_id)
        if run is not None and run.status in ACTIVE_STATUSES and run.cancel_requested_at is None:
            run.cancel_requested_at = run.updated_at = datetime.now(UTC)
            if run.status != "running":
                run.status = "cancelled"
                run.pending_question = None
        return run

    async def cancellation_pending(self, run_id: UUID, resume_seq: int, generation: int) -> bool:
        run = self.runs.get(run_id)
        return bool(
            run is not None
            and run.status == "running"
            and run.cancel_requested_at is not None
            and run.resume_seq == resume_seq
            and run.reconcile_attempts == generation
        )

    async def finish_requested_cancellation(
        self, run_id: UUID, resume_seq: int, generation: int, *, storage=None
    ) -> bool:
        if not await self.cancellation_pending(run_id, resume_seq, generation):
            return False
        run = self.runs[run_id]
        run.pending_question = None
        return self._transition(
            run_id,
            ("running",),
            "cancelled",
            expected_resume_seq=resume_seq,
            expected_reconcile_attempts=generation,
        )

    async def cancel_stale_running_runs(
        self, *, stale_running_seconds: float, limit: int, storage=None
    ) -> list[UUID]:
        cutoff = datetime.now(UTC) - timedelta(seconds=stale_running_seconds)
        selected = []
        for run in self.runs.values():
            if (
                run.last_heartbeat_at or run.updated_at
            ) < cutoff and await self.finish_requested_cancellation(
                run.id, run.resume_seq, run.reconcile_attempts
            ):
                selected.append(run.id)
                if len(selected) == limit:
                    break
        return selected

    @staticmethod
    def _reconciled(run: Run) -> ReconciledRun:
        return ReconciledRun(
            run.id,
            run.session_id,
            run.reconcile_attempts,
            run.reconcile_pending,
            run.resume_seq,
            run.last_queue_check_at or run.updated_at,
        )

    async def fail_exhausted_stale_running_runs(
        self, *, stale_running_seconds: float, max_reconcile_attempts: int, limit: int = 100
    ) -> list[UUID]:
        cutoff = datetime.now(UTC) - timedelta(seconds=stale_running_seconds)
        candidates = [
            run
            for run in self.runs.values()
            if run.status == "running"
            and run.cancel_requested_at is None
            and (run.last_heartbeat_at or run.updated_at) < cutoff
            and run.reconcile_attempts >= max_reconcile_attempts
        ][:limit]
        for run in candidates:
            self._transition(
                run.id,
                ("running",),
                "failed",
                expected_reconcile_attempts=run.reconcile_attempts,
                expected_resume_seq=run.resume_seq,
            )
        return [run.id for run in candidates]

    async def requeue_stale_running_runs(
        self, *, stale_running_seconds: float, max_reconcile_attempts: int, limit: int = 100
    ) -> list[ReconciledRun]:
        cutoff = datetime.now(UTC) - timedelta(seconds=stale_running_seconds)
        candidates = [
            run
            for run in self.runs.values()
            if run.status == "running"
            and run.cancel_requested_at is None
            and (run.last_heartbeat_at or run.updated_at) < cutoff
            and run.reconcile_attempts < max_reconcile_attempts
        ][:limit]
        for run in candidates:
            self._transition(
                run.id,
                ("running",),
                "queued",
                expected_reconcile_attempts=run.reconcile_attempts,
                expected_resume_seq=run.resume_seq,
            )
            run.reconcile_attempts += 1
            run.reconcile_pending = True
        return [self._reconciled(run) for run in candidates]

    async def list_stale_queued_runs(
        self, *, stale_queued_seconds: float, limit: int = 100
    ) -> list[ReconciledRun]:
        cutoff = datetime.now(UTC) - timedelta(seconds=stale_queued_seconds)
        candidates = sorted(
            (
                r
                for r in self.runs.values()
                if r.status == "queued" and (r.last_queue_check_at or r.updated_at) < cutoff
            ),
            key=lambda r: (r.last_queue_check_at or r.updated_at, r.id),
        )[:limit]
        return [self._reconciled(run) for run in candidates]

    def _queued_snapshot_matches(
        self,
        run_id: UUID,
        expected_reconcile_attempts: int,
        expected_resume_seq: int,
        expected_last_checked_at: datetime | None = None,
    ) -> bool:
        run = self.runs.get(run_id)
        return (
            run is not None
            and run.status == "queued"
            and run.reconcile_attempts == expected_reconcile_attempts
            and run.resume_seq == expected_resume_seq
            and (
                expected_last_checked_at is None
                or (run.last_queue_check_at or run.updated_at) == expected_last_checked_at
            )
        )

    async def bump_stale_queued_run(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
        expected_resume_seq: int = 0,
        expected_last_checked_at: datetime | None = None,
    ) -> ReconciledRun | None:
        if not self._queued_snapshot_matches(
            run_id, expected_reconcile_attempts, expected_resume_seq, expected_last_checked_at
        ):
            return None
        run = self.runs[run_id]
        if run.reconcile_pending:
            return None
        run.reconcile_attempts += 1
        run.reconcile_pending = True
        run.last_queue_check_at = datetime.now(UTC)
        return self._reconciled(run)

    async def fail_stale_queued_run(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
        expected_resume_seq: int = 0,
        expected_last_checked_at: datetime | None = None,
    ) -> bool:
        if (
            not self._queued_snapshot_matches(
                run_id, expected_reconcile_attempts, expected_resume_seq, expected_last_checked_at
            )
            or self.runs[run_id].reconcile_pending
        ):
            return False
        return self._transition(
            run_id,
            ("queued",),
            "failed",
            expected_reconcile_attempts=expected_reconcile_attempts,
            expected_resume_seq=expected_resume_seq,
        )

    async def confirm_reconcile_enqueue(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
        expected_resume_seq: int = 0,
    ) -> bool:
        if (
            not self._queued_snapshot_matches(
                run_id, expected_reconcile_attempts, expected_resume_seq
            )
            or not self.runs[run_id].reconcile_pending
        ):
            return False
        self.runs[run_id].reconcile_pending = False
        return True

    async def mark_queued_run_checked(
        self,
        run_id: UUID,
        *,
        expected_reconcile_attempts: int,
        expected_resume_seq: int = 0,
        expected_last_checked_at: datetime | None = None,
    ) -> bool:
        if not self._queued_snapshot_matches(
            run_id, expected_reconcile_attempts, expected_resume_seq, expected_last_checked_at
        ):
            return False
        self.runs[run_id].last_queue_check_at = datetime.now(UTC)
        return True
