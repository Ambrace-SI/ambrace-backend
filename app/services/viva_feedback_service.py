"""Write a concluded viva's feedback from its transcript, once, outside the request.

Why not inside the request: API Gateway and the API's Lambda both stop at 30 s,
and evaluating a transcript is a model call that can be slower than that. So the
work is in two halves:

- `generate` is what `POST /viva/{id}/feedback` calls. It reports the state, or
  takes a short queued lease and starts the writer. It never calls the model, so
  the API builds this service without an evaluator, and is safe to repeat: the
  client asks again until the answer is "ready".
- `write` is the worker's entry. It claims the queued lease by replacing it with
  a run lease, evaluates the transcript, and saves the report or a failure mark.
  A start delivered twice or late carries a lease that is no longer stored, so
  it stops without calling the model. It never raises.

The request checked that the account exists; the worker runs later and checks
again, before the claim and before the model call, so a transcript is never sent
to the model once account deletion has begun. A failure after the claim leaves
a failure mark rather than a held lease, when storage allows.

State is derived from what is stored on the session, not kept in a status field:
- `feedback` saved: ready.
- `feedback_lease_until` in the future: queued or being written; "pending".
- `feedback_failed_at` set and recent: the last run failed. `generate` clears it
  and raises `FeedbackFailed` (HTTP 503), so asking again starts a fresh run.
- none of these: not started, or a run died; `generate` starts one.
A run lease outlives the worker function's timeout, so it can only expire after
its writer has stopped.
"""

import asyncio
import datetime
import logging
from collections.abc import Sequence
from typing import Literal, Protocol

from app.curriculum.resolve import KnownChapter, known_chapter
from app.db.models import VivaSession, utc_now
from app.db.session_repository import (
    SessionConflict,
    SessionNotFound,
    SessionRepository,
)
from app.domain.curriculum import CUSTOM_TOPIC_PREFIX
from app.domain.learning import (
    ChapterLearning,
    EvidenceFinding,
    LearningEvidence,
    dropped_as_padding,
    known_concepts,
    previous_stages,
    resolve_keys,
)
from app.evaluation.contracts import (
    EvaluationInput,
    KnownConcept,
    Transcript,
    VivaReport,
)
from app.evaluation.ports import EvaluationFailed, VivaEvaluator
from app.interfaces.learner_memory import (
    MEMORY_READ_TIMEOUT_SECONDS,
    MEMORY_WRITE_TIMEOUT_SECONDS,
    LearnerMemory,
)
from app.interfaces.report_starter import ReportStarter, ReportStartFailed
from app.interfaces.transcript_store import TranscriptStore

logger = logging.getLogger(__name__)

# Reports are written by a worker, not inside the request, so these are not
# bound by the 30 s request limit.
# The whole evaluation; leaves the 120 s worker time for storage writes.
EVALUATION_DEADLINE_SECONDS = 105
# From queuing a report until the worker claims it.
QUEUED_LEASE = datetime.timedelta(seconds=20)
# The worker's claim; outlives the worker function's 120 s timeout.
RUN_LEASE = datetime.timedelta(seconds=130)
# A rename can win the write a claim needs; more than this is not a rename.
CLAIM_ATTEMPTS = 3
# How long a failed attempt is reported before asking again starts a new one.
FAILURE_VISIBLE = datetime.timedelta(seconds=150)

FeedbackStatus = Literal["ready", "pending"]


class ResultRecorder(Protocol):
    """Passes a finished viva on to the assignment it was started from."""

    async def record(self, session: VivaSession) -> None: ...


class AccountGate(Protocol):
    """Says whether an account's deletion has begun."""

    async def is_deleted(self, user_id: str) -> bool: ...


class NoEvaluator(Exception):
    """The writer has no evaluator: the model setting could not build one."""


class FeedbackUnavailable(Exception):
    """The session is not concluded or has no transcript to write from."""


class FeedbackFailed(Exception):
    """The last run failed or could not be started; asking again starts another."""


def evaluation_input(
    session: VivaSession,
    transcript: Transcript,
    known: Sequence[KnownConcept] = (),
) -> EvaluationInput:
    """What the agent may read: the transcript, the scope the student chose, and
    the names of concepts met in earlier vivas."""
    selection = session.curriculum_selection
    chapter = selection.chapters[0] if selection and selection.chapters else None
    topics = chapter.topics if chapter else []
    return EvaluationInput(
        transcript=transcript,
        class_level=int(session.class_level),
        topic=session.topic,
        board=session.board,
        subject=selection.subject_name if selection else None,
        chapter=chapter.name if chapter else None,
        topics=[t.name for t in topics if not t.id.startswith(CUSTOM_TOPIC_PREFIX)],
        custom_topics=[t.name for t in topics if t.id.startswith(CUSTOM_TOPIC_PREFIX)],
        known_concepts=list(known),
        student_name=session.student_name,
    )


def _viva_time(session: VivaSession) -> datetime.datetime:
    """Never the current time, so remembering a viva twice changes nothing."""
    return session.ended_at or session.started_at


def learning_evidence(
    session: VivaSession, chapter: KnownChapter
) -> LearningEvidence | None:
    """What the saved report shows about the chapter, or None if nothing usable."""
    report = session.feedback
    if report is None or report.evidence_status != "assessed":
        return None
    findings = [
        EvidenceFinding(
            concept_key=finding.concept_key,
            name=finding.concept,
            stage=finding.stage,
            support=finding.support,
        )
        for finding in report.concepts
        if finding.concept_key is not None and finding.stage is not None
    ]
    if not findings:
        return None
    return LearningEvidence(
        source="viva",
        source_id=session.id,
        at=_viva_time(session),
        chapter=chapter.ref,
        subject_name=chapter.subject_name,
        chapter_name=chapter.chapter_name,
        findings=findings,
    )


def _without_keys(report: VivaReport) -> VivaReport:
    """The model fills `concept_key` on every call; only code may keep one."""
    return report.model_copy(
        update={
            "concepts": [
                finding.model_copy(update={"concept_key": None})
                for finding in report.concepts
            ]
        }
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
        evaluator: VivaEvaluator | None,
        results: ResultRecorder | None = None,
        memory: LearnerMemory | None = None,
        *,
        starter: ReportStarter | None = None,
        accounts: AccountGate | None = None,
    ) -> None:
        self.repository = repository
        self.transcripts = transcripts
        self.evaluator = evaluator
        self.results = results
        self.memory = memory
        self.starter = starter
        self.accounts = accounts

    async def generate(self, session_id: str, user_id: str) -> dict:
        """Return the feedback, or start its writer if nothing is writing it."""
        session = await self.repository.get_session_for_user(user_id, session_id)
        if session.status != "completed":
            raise FeedbackUnavailable
        if session.feedback is not None:
            # A repeat call retries whichever of these failed before.
            await self._pass_on_result(session)
            await self._remember(session)
            return _response(session)
        now = utc_now()
        if session.feedback_lease_until and session.feedback_lease_until > now:
            return _response(session)
        failed_at = session.feedback_failed_at
        if failed_at is not None and now - failed_at < FAILURE_VISIBLE:
            # Reported once: with the mark cleared, asking again starts a run.
            session.feedback_failed_at = None
            try:
                await self.repository.update_session(session)
            except SessionConflict:
                # Another call cleared it first. Still a failure, never a 409:
                # clients read that as "no transcript", which has no retry.
                pass
            raise FeedbackFailed
        if await self.transcripts.get(user_id, session_id) is None:
            raise FeedbackUnavailable

        lease = now + QUEUED_LEASE
        session.feedback_lease_until = lease
        session.feedback_failed_at = None
        try:
            await self.repository.update_session(session)
        except SessionConflict:
            # Another request took the lease or finished first.
            winner = await self.repository.get_session_for_user(user_id, session_id)
            return _response(winner)

        try:
            if self.starter is None:
                raise ReportStartFailed
            await self.starter.start(user_id, session_id, lease)
        except Exception as error:
            logger.error(
                "event=viva_feedback_start_failed error_type=%s",
                type(error).__name__,
            )
            try:
                await self._save(session, lease, None)
            except Exception as release_error:
                # The queued lease runs out by itself.
                logger.error(
                    "event=viva_feedback_release_failed error_type=%s",
                    type(release_error).__name__,
                )
            raise FeedbackFailed from None
        return _response(session)

    async def write(
        self, session_id: str, user_id: str, lease: datetime.datetime
    ) -> None:
        """Write the report queued under `lease`. The worker's entry; never raises.

        Nothing reads a failure from here: the session holds the outcome, and a
        run that stopped early is started again once its lease has run out.
        """
        try:
            await self._write(session_id, user_id, lease)
        except Exception as error:
            logger.error(
                "event=viva_feedback_write_stopped error_type=%s",
                type(error).__name__,
            )

    async def _write(
        self, session_id: str, user_id: str, lease: datetime.datetime
    ) -> None:
        if await self._account_closed(user_id):
            return
        claimed = await self._claim(session_id, user_id, lease)
        if claimed is None:
            return
        session, run_lease = claimed
        try:
            if self.evaluator is None:
                # A failed run, recorded below, not a report left queued.
                raise NoEvaluator
            saved = await self._write_claimed(session, run_lease, self.evaluator)
        except Exception as error:
            # Never the message: errors can carry transcript or feedback text.
            logger.error(
                "event=viva_feedback_write_stopped error_type=%s",
                type(error).__name__,
            )
            # Leave a failure the next call reports, not a lease held for two
            # minutes. If this fails too, the lease running out is the fallback.
            await self._save(session, run_lease, None, failed=True)
            return
        # Outside the guard above: nothing after the save may undo the report.
        if saved is not None:
            await self._pass_on_result(saved)
            await self._remember(saved)

    async def _account_closed(self, user_id: str) -> bool:
        return self.accounts is not None and await self.accounts.is_deleted(user_id)

    async def _claim(
        self, session_id: str, user_id: str, lease: datetime.datetime
    ) -> tuple[VivaSession, datetime.datetime] | None:
        """Replace the queued lease with a run lease, or None if it is not ours.

        A second delivery of the same start finds another lease and stops. A
        write conflict alone does not mean that: a rename changes the revision
        too, so the session is read again and the claim retried. The client
        retries a write whose answer was lost, and that retry conflicts with the
        write that landed: finding our own run lease stored means we hold it.
        """
        attempted: datetime.datetime | None = None
        for _ in range(CLAIM_ATTEMPTS):
            try:
                session = await self.repository.get_session_for_user(
                    user_id, session_id
                )
            except SessionNotFound:
                return None
            if session.feedback is not None:
                return None
            stored = session.feedback_lease_until
            if attempted is not None and stored == attempted:
                return session, attempted
            if stored != lease:
                return None
            run_lease = attempted = utc_now() + RUN_LEASE
            session.feedback_lease_until = run_lease
            try:
                await self.repository.update_session(session)
            except SessionConflict:
                continue
            return session, run_lease
        logger.warning("event=viva_feedback_claim_abandoned")
        return None

    async def _write_claimed(
        self,
        session: VivaSession,
        run_lease: datetime.datetime,
        evaluator: VivaEvaluator,
    ) -> VivaSession | None:
        """Evaluate and save under the run lease; the session if a report was saved."""
        transcript = await self.transcripts.get(session.user_id, session.id)
        if transcript is None:
            # No failure mark: the next call answers "no transcript" itself.
            await self._save(session, run_lease, None)
            return None
        recalled = await self._recall(session)
        known: list[KnownConcept] = []
        # A set viva's report is copied to whoever set it, and the evaluator
        # reuses the names it is offered, so it is offered none from memory.
        if recalled is not None and session.assignment is None:
            known = [
                KnownConcept(key=key, name=name)
                for key, name in known_concepts(recalled[1])
            ]
        # Last look before the transcript leaves for the model.
        if await self._account_closed(session.user_id):
            await self._save(session, run_lease, None)
            return None
        feedback = await self._evaluate(evaluator, session, transcript, known)
        if feedback is None:
            await self._save(session, run_lease, None, failed=True)
            return None
        offered = {concept.key for concept in known}
        feedback = self._with_memory(feedback, recalled, offered, session)
        return await self._save(session, run_lease, feedback)

    async def _evaluate(
        self,
        evaluator: VivaEvaluator,
        session: VivaSession,
        transcript: Transcript,
        known: Sequence[KnownConcept],
    ) -> VivaReport | None:
        try:
            return await asyncio.wait_for(
                evaluator.evaluate(evaluation_input(session, transcript, known)),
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
                evaluator.id,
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
        *,
        failed: bool = False,
    ) -> VivaSession:
        """Save the outcome and release the lease, only while the lease is still ours.

        The lease's expiry doubles as a fencing token: a writer that stalled
        past its lease, while another run took over, finds a different
        lease and drops its own result instead of overwriting the newer work.
        A concurrent rename leaves the lease unchanged, so the save is retried.
        `failed` leaves the mark that the next call reports as a failed run.
        """
        failed_at = utc_now() if failed else None

        def apply(target: VivaSession) -> None:
            target.feedback = feedback
            target.feedback_lease_until = None
            if failed_at is not None:
                target.feedback_failed_at = failed_at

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

    async def _recall(
        self, session: VivaSession
    ) -> tuple[KnownChapter, ChapterLearning | None] | None:
        """The chapter and what is remembered of it, or None when memory does not apply."""
        if self.memory is None or not self.memory.enabled:
            return None
        try:
            chapter = known_chapter(session.curriculum_selection)
            if chapter is None:
                return None
            async with asyncio.timeout(MEMORY_READ_TIMEOUT_SECONDS):
                record = await self.memory.chapter(session.user_id, chapter.ref)
            return chapter, record
        except Exception as error:
            logger.error(
                "event=learner_memory_read_failed error_type=%s",
                type(error).__name__,
            )
            return None

    def _with_memory(
        self,
        report: VivaReport,
        recalled: tuple[KnownChapter, ChapterLearning | None] | None,
        offered: set[str],
        session: VivaSession,
    ) -> VivaReport:
        """The report with keys set by code and the stages its concepts moved from."""
        if recalled is None:
            return _without_keys(report)
        _, record = recalled
        try:
            # Only unstaged findings are dropped, so `progress` still agrees.
            findings = [
                f
                for f in report.concepts
                if not dropped_as_padding(f.concept_key, f.stage is not None, offered)
            ]
            keys = resolve_keys(
                [(f.concept_key, f.concept, f.stage is not None) for f in findings],
                offered,
            )
            return report.model_copy(
                update={
                    "concepts": [
                        f.model_copy(update={"concept_key": key})
                        for f, key in zip(findings, keys, strict=True)
                    ],
                    "previous_stages": previous_stages(
                        record,
                        [key for key in keys if key is not None],
                        session.id,
                        _viva_time(session),
                    ),
                }
            )
        except Exception as error:
            logger.error(
                "event=learner_memory_apply_failed error_type=%s",
                type(error).__name__,
            )
            return _without_keys(report)

    async def _remember(self, session: VivaSession) -> None:
        """Record what the saved report shows; asking again retries a failure.

        Built from the session as stored, so a writer that lost its lease
        records the winner's report or nothing.
        """
        if self.memory is None or not self.memory.enabled:
            return
        try:
            chapter = known_chapter(session.curriculum_selection)
            if chapter is None:
                return
            evidence = learning_evidence(session, chapter)
            if evidence is None:
                return
            async with asyncio.timeout(MEMORY_WRITE_TIMEOUT_SECONDS):
                await self.memory.record(session.user_id, evidence)
        except Exception as error:
            logger.error(
                "event=learner_memory_record_failed error_type=%s",
                type(error).__name__,
            )
