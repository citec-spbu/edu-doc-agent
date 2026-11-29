"""Проверки транзакции /reply и компенсации в PostgreSQL."""

import asyncio
from collections.abc import Iterator
from uuid import UUID

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from edu_doc_agent.dao import DocumentDAO, MessageDAO, Run, Session, SessionRunDAO
from tests.integration.dao.support import Database

pytestmark = pytest.mark.integration
_SESSION_ID = "reply-transactions"
_QUESTION = {"type": "clarification", "question": "Какой план?"}


@pytest.fixture
def sessions(migrated_database: Database) -> Iterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(migrated_database.url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        asyncio.run(engine.dispose())


async def _waiting_run(
    sessions: async_sessionmaker[AsyncSession], *, legacy: bool = False
) -> tuple[SessionRunDAO, Run, UUID]:
    dao = SessionRunDAO(sessions)
    queued = await dao.create_queued_run(_SESSION_ID)
    assert await dao.claim_run_for_execution(queued.id) == 0
    assert await dao.mark_run_waiting_for_input(queued.id, pending_question=_QUESTION)
    if legacy:
        async with sessions() as db:
            await db.execute(
                update(Run).where(Run.id == queued.id).values(pending_question=_QUESTION)
            )
            await db.commit()
    run = await dao.get_run(_SESSION_ID, queued.id)
    assert run is not None and run.pending_question_with_id is not None
    return dao, run, UUID(run.pending_question_with_id["question_id"])


def test_reply_does_not_hold_run_while_waiting_for_session(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async def scenario() -> None:
        dao, run, question_id = await _waiting_run(sessions)
        async with sessions() as registration, sessions() as observer:
            pid = await registration.scalar(text("SELECT pg_backend_pid()"))
            await registration.execute(
                select(Session.id).where(Session.id == _SESSION_ID).with_for_update()
            )
            reply = asyncio.create_task(
                dao.resume_waiting_run(_SESSION_ID, run.id, question_id=question_id, answer="2026")
            )
            try:
                while True:
                    blocked = await observer.scalar(
                        text(
                            "SELECT EXISTS (SELECT FROM pg_stat_activity "
                            "WHERE :pid = ANY(pg_blocking_pids(pid)))"
                        ),
                        {"pid": pid},
                    )
                    if blocked:
                        break
                    await observer.rollback()
                    assert not reply.done()
                    await asyncio.sleep(0.01)

                # Ответ ждёт Session. PostgreSQL разрешает взять Run FOR SHARE без ожидания.
                locked = await registration.scalar(
                    select(Run.id).where(Run.id == run.id).with_for_update(read=True, nowait=True)
                )
                assert locked == run.id
                output = await DocumentDAO.register_output_document_in_session(
                    registration,
                    session_id=_SESSION_ID,
                    run_id=run.id,
                    filename="protocol.md",
                    content_type="text/markdown",
                    size_bytes=10,
                    storage_key="synthetic/reply-protocol",
                    kind="check_protocol",
                    lock_session=False,
                )
                await registration.commit()
                result = await reply
                assert result is not None and result.run.status == "queued"
                assert await DocumentDAO(sessions).get_document(_SESSION_ID, output.id) is not None
            finally:
                reply.cancel()
                await asyncio.gather(reply, return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("claimed", [False, True], ids=["unclaimed", "claimed-and-requeued"])
def test_failed_enqueue_restores_question_only_before_claim(
    sessions: async_sessionmaker[AsyncSession], claimed: bool
) -> None:
    async def scenario() -> None:
        dao, run, question_id = await _waiting_run(sessions, legacy=True)
        resumed = await dao.resume_waiting_run(
            _SESSION_ID, run.id, question_id=question_id, answer="2026"
        )
        assert resumed is not None
        seq = resumed.run.resume_seq
        if claimed:
            assert await dao.claim_run_for_execution(run.id, expected_resume_seq=seq) == 0
            assert await dao.requeue_running_run(run.id, expected_resume_seq=seq)

        compensated = await dao.compensate_failed_resume(
            run.id,
            expected_resume_seq=seq,
            expected_reconcile_attempts=0,
            pending_question=resumed.previous_pending_question,
        )
        assert compensated is not claimed
        current = await dao.get_run(_SESSION_ID, run.id)
        assert current is not None and current.resume_seq == seq
        messages = await MessageDAO(sessions).list_by_session(_SESSION_ID)
        if claimed:
            assert current.status == "queued"
            assert current.pending_question is None
            assert [(message.sequence, message.content) for message in messages] == [
                (seq - 1, _QUESTION["question"]),
                (seq, "2026"),
            ]
        else:
            assert current.status == "waiting_for_input"
            assert current.pending_question == {**_QUESTION, "question_id": str(question_id)}
            assert [(message.sequence, message.content) for message in messages] == [
                (seq - 1, _QUESTION["question"])
            ]
            retry = await dao.resume_waiting_run(
                _SESSION_ID, run.id, question_id=question_id, answer="2026"
            )
            assert retry is not None and retry.run.resume_seq == seq + 1

    asyncio.run(asyncio.wait_for(scenario(), 10))
