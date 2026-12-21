"""Write a concluded viva's feedback from its transcript, once, within a request.

Why a separate call from concluding: API Gateway and the Lambda both stop at
30 s, and evaluating a transcript is a model call that can be slow or fail.
Saving the transcript must never wait on that. The browser asks for the feedback next;
the call is safe to repeat, and is what a server-side worker or a backfill
would call later.

State is derived from what is stored, not kept in a separate status field:
- `feedback` saved: ready.
- `feedback_lease_until` in the future: another request is writing it.
- neither: not written yet; this request writes it.
A failed attempt releases the lease and raises `FeedbackFailed` (HTTP 503),
so asking again retries. A lease outlives the evaluation deadline, so it can
only expire after its writer has stopped.
"""

import asyncio
import datetime
import logging
from typing import Literal, Protocol

from app.db.models import VivaSession, utc_now
from app.db.session_repository import SessionConflict, SessionRepository
from app.evaluation.contracts import EvaluationInput, Transcript, VivaReport
from app.evaluation.ports import EvaluationFailed, VivaEvaluator
from app.interfaces.transcript_store import TranscriptStore

logger = logging.getLogger(__name__)

# Leaves time for storage writes inside the 30 s request limit.
EVALUATION_DEADLINE_SECONDS = 24
LEASE = datetime.timedelta(seconds=40)

FeedbackStatus = Literal["ready", "pending"]


class ResultRecorder(Protocol):
    """Passes a finished viva on to the assignment it was started from."""

    async def record(self, session: VivaSession) -> None: ...


class FeedbackUnavailable(Exception):
    """The session is not concluded or has no transcript to write from."""


class FeedbackFailed(Exception):
    """This attempt failed; the lease is released, so asking again retries."""


def evaluation_input(session: VivaSession, transcript: Transcript) -> EvaluationInput:
    """What the agent may read: the transcript and the scope the student chose."""
    selection = session.curriculum_selection
    chapters = selection.chapters if selection else []
    topics = [topic for chapter in chapters for topic in chapter.topics]
    return EvaluationInput(
        transcript=transcript,
        class_level=int(session.class_level),
        topic=session.topic,
        board=session.board,
        subject=selection.subject_name if selection else None,
        # A wider viva names every chapter it drew from.
        chapter=", ".join(c.name for c in chapters) or None,
        topics=[t.name for t in topics if not t.id.startswith("custom-topic-")],
        custom_topics=[t.name for t in topics if t.id.startswith("custom-topic-")],
        student_name=session.student_name,
    )


def feedback_status(session: VivaSession) -> FeedbackStatus:
    return "ready" if session.feedback is not None else "pending"


def _response(session: VivaSession) -> dict:
    return {"status": feedback_status(session), "feedback": session.feedback}


class VivaFeedbackService:
    def __init__(
        self,
        repository: SessionRepository,
        transcripts: TranscriptStore,
        evaluator: VivaEvaluator,
        results: ResultRecorder | None = None,
    ) -> None:
        self.repository = repository
        self.transcripts = transcripts
        self.evaluator = evaluator
        self.results = results

    async def generate(self, session_id: str, user_id: str) -> dict:
        """Return the feedback, writing it first if nobody else is."""
        session = await self.repository.get_session_for_user(user_id, session_id)
        if session.status != "completed":
            raise FeedbackUnavailable
        if session.feedback is not None:
            # A repeat call retries passing a result on that failed before.
            await self._pass_on_result(session)
            return _response(session)
        now = utc_now()
        if session.feedback_lease_until and session.feedback_lease_until > now:
            return _response(session)

        lease = now + LEASE
        session.feedback_lease_until = lease
        try:
            await self.repository.update_session(session)
        except SessionConflict:
            # Another request took the lease or finished first.
            winner = await self.repository.get_session_for_user(user_id, session_id)
            return _response(winner)

        transcript = await self.transcripts.get(user_id, session_id)
        if transcript is None:
            await self._save(session, lease, None)
            raise FeedbackUnavailable
        feedback = await self._evaluate(session, transcript)
        if feedback is None:
            await self._save(session, lease, None)
            raise FeedbackFailed
        session = await self._save(session, lease, feedback)
        await self._pass_on_result(session)
        return _response(session)

    async def _evaluate(
        self, session: VivaSession, transcript: Transcript
    ) -> VivaReport | None:
        try:
            return await asyncio.wait_for(
                self.evaluator.evaluate(evaluation_input(session, transcript)),
                EVALUATION_DEADLINE_SECONDS,
            )
        except Exception as error:
            # Never the message: errors can carry transcript or feedback text.
            # `kind` says whether the provider or grounding failed; `status` is
            # the provider's HTTP status (503 overloaded, 429 quota), if any.
            kind, status = (
                (error.kind, error.status)
                if isinstance(error, EvaluationFailed)
                else ("other", None)
            )
            logger.error(
                "event=viva_feedback_failed generator=%s error_type=%s kind=%s "
                "status=%s",
                self.evaluator.id,
                type(error).__name__,
                kind,
                status,
            )
            return None

    async def _save(
        self,
        session: VivaSession,
        lease: datetime.datetime,
        feedback: VivaReport | None,
    ) -> VivaSession:
        """Save the outcome and release the lease, only while the lease is still ours.

        The lease's expiry doubles as a fencing token: a writer that stalled
        past its lease, while another request took over, finds a different
        lease and drops its own result instead of overwriting the newer work.
        A concurrent rename leaves the lease unchanged, so the save is retried.
        """

        def apply(target: VivaSession) -> None:
            target.feedback = feedback
            target.feedback_lease_until = None

        apply(session)
        try:
            await self.repository.update_session(session)
        except SessionConflict:
            current = await self.repository.get_session_for_user(
                session.user_id, session.id
            )
            if current.feedback_lease_until != lease:
                logger.warning("event=viva_feedback_lease_lost")
                return current
            apply(current)
            await self.repository.update_session(current)
            session = current
        return session

    async def _pass_on_result(self, session: VivaSession) -> None:
        """Give a set viva's feedback to whoever set it, without risking the student's.

        The student's feedback is already saved and must still be shown, so a
        failure here is logged and swallowed; asking again retries it.
        """
        if self.results is None or session.assignment is None:
            return
        try:
            await self.results.record(session)
        except Exception as error:
            logger.error(
                "event=assignment_result_record_failed error_type=%s",
                type(error).__name__,
            )
