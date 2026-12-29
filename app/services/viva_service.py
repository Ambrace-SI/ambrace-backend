"""Session lifecycle and assessment rules, independent of DynamoDB expressions."""

import asyncio
import datetime
import logging
from typing import Protocol

from app.core.config import settings
from app.curriculum.planner import draw_topics, topic_budget
from app.curriculum.resolve import (
    adopt_selection,
    known_chapter,
    resolve_scope,
    stored_chapter,
)
from app.db.models import (
    AssignmentRef,
    VivaSession,
    new_session_id,
    utc_now,
)
from app.db.profile_repository import UserProfile
from app.db.session_repository import SessionConflict, SessionRepository
from app.domain.curriculum import CurriculumSelection, viva_title
from app.domain.learning import prior_learning_block
from app.evaluation.contracts import Transcript
from app.interfaces.learner_memory import MEMORY_READ_TIMEOUT_SECONDS, LearnerMemory
from app.interfaces.llm_client import LLMClient
from app.interfaces.transcript_store import TranscriptStore
from app.schemas.viva import VivaStartRequest
from app.services.assessment_prompt import question_budget

SESSION_EXPIRY_GRACE = datetime.timedelta(minutes=2)

# How a profile's board reads in prompts. "Other" names nothing, so the
# examiner and the evaluator fall back to the class level alone.
BOARD_NAMES = {"CBSE": "CBSE", "ICSE": "ICSE", "STATE_BOARD": "State board"}

logger = logging.getLogger(__name__)


class ProfileReader(Protocol):
    async def get(self, user_id: str) -> UserProfile | None: ...


def _scoped(viva_request: VivaStartRequest) -> VivaStartRequest:
    """Replace what the client asked for with the scope this viva will cover.

    IDs are named from the catalog, and a whole chapter is narrowed to a few
    topics that fit the viva. A selection the catalog does not recognise (an
    older app's bundled catalog) is used exactly as sent.
    """
    if viva_request.curriculum_scope is not None:
        chosen, subject = resolve_scope(
            int(viva_request.class_level), viva_request.curriculum_scope
        )
    elif viva_request.curriculum_selection is not None:
        chosen, known = adopt_selection(viva_request.curriculum_selection)
        if known is None:
            return viva_request
        subject = known
    else:
        return viva_request
    budget = topic_budget(
        question_budget(settings.VIVA_SESSION_DURATION_MINUTES)["min"]
    )
    return viva_request.model_copy(
        update={
            "curriculum_selection": draw_topics(chosen, subject, budget),
            "curriculum_scope": None,
            # Titled by what was chosen, not by the topics drawn from it.
            "topic": viva_title(chosen),
        }
    )


class VivaService:
    """Apply session business rules without exposing storage expressions to routes."""

    def __init__(
        self,
        llm_client: LLMClient,
        repository: SessionRepository,
        profiles: ProfileReader | None = None,
        transcripts: TranscriptStore | None = None,
        memory: LearnerMemory | None = None,
    ) -> None:
        """Inject provider provisioning and storage without coupling routes to either implementation."""
        self.llm_client = llm_client
        self.repository = repository
        self.profiles = profiles
        self.transcripts = transcripts
        self.memory = memory

    def _transcript_store(self) -> TranscriptStore:
        if self.transcripts is None:
            raise RuntimeError("VivaService needs a TranscriptStore for transcripts")
        return self.transcripts

    async def _board(self, user_id: str) -> str | None:
        """The student's board, from their profile, for the examiner and the report."""
        if self.profiles is None:
            return None
        profile = await self.profiles.get(user_id)
        return BOARD_NAMES.get(profile.board) if profile and profile.board else None

    async def _prior_learning(
        self,
        viva_request: VivaStartRequest,
        user_id: str,
        assignment: AssignmentRef | None,
    ) -> dict[str, object] | None:
        """What earlier vivas on this chapter showed, for the examiner.

        A set viva gets none, so every student in the group starts equal.
        """
        if self.memory is None or assignment is not None:
            return None
        try:
            chapter = known_chapter(viva_request.curriculum_selection)
            if chapter is None:
                return None
            async with asyncio.timeout(MEMORY_READ_TIMEOUT_SECONDS):
                record = await self.memory.chapter(user_id, chapter.ref)
            return prior_learning_block(record, utc_now())
        except Exception as error:
            logger.error(
                "event=learner_memory_read_failed error_type=%s",
                type(error).__name__,
            )
            return None

    async def start_new_viva_session(
        self,
        viva_request: VivaStartRequest,
        user_id: str,
        assignment: AssignmentRef | None = None,
    ) -> dict:
        """Provision a usable credential before persisting the viva and its original deadline."""
        viva_request = _scoped(viva_request)
        # Both are the server's to say, never the client's, so both are set on
        # every start, even to None.
        viva_request = viva_request.model_copy(
            update={
                "board": await self._board(user_id),
                "prior_learning": await self._prior_learning(
                    viva_request, user_id, assignment
                ),
            }
        )
        # A failed token request must not leave a session that was never usable.
        token_data = await self.llm_client.create_ephemeral_token(viva_request)
        now = utc_now()
        session = VivaSession(
            id=new_session_id(now),
            user_id=user_id,
            student_name=viva_request.student_name,
            title=viva_request.topic,
            topic=viva_request.topic,
            class_level=viva_request.class_level,
            session_type=viva_request.session_type or "viva",
            curriculum_selection=(
                CurriculumSelection.model_validate(
                    viva_request.curriculum_selection.model_dump()
                )
                if viva_request.curriculum_selection
                else None
            ),
            started_at=now,
            updated_at=now,
            assignment=assignment,
            board=viva_request.board,
            language=viva_request.language,
            expires_at=now
            + datetime.timedelta(minutes=token_data["session_duration_minutes"])
            + SESSION_EXPIRY_GRACE,
        )
        await self.repository.create_session(session)
        return {
            "viva_session_id": session.id,
            "ephemeral_token": token_data["token"],
            "google_model": token_data.get("model_name", "unknown-model"),
            "session_duration_minutes": token_data["session_duration_minutes"],
            "voice_name": token_data["voice_name"],
            "language": session.language,
            "vad_profile": token_data.get("vad_profile"),
            "google_api_version": token_data.get("google_api_version", "v1beta"),
            "token_expires_at": token_data.get("token_expires_at"),
            "new_session_expires_at": token_data.get("new_session_expires_at"),
            "session_resumption_enabled": token_data.get(
                "session_resumption_enabled", False
            ),
            "session_deadline_at": now
            + datetime.timedelta(minutes=token_data["session_duration_minutes"]),
        }

    async def _reconcile_expired_session(self, session: VivaSession) -> VivaSession:
        """Expire only records being read, avoiding a scheduled table scan.

        The grace period allows final browser delivery after the provider's session
        duration. A concurrent completion wins over our stale expiry attempt.
        History is retained; DynamoDB TTL would delete it, not update its status.
        """
        now = utc_now()
        if (
            session.status == "in_progress"
            and session.expires_at
            and session.expires_at <= now
        ):
            session.status = "abandoned"
            session.ended_at = now
            try:
                await self.repository.update_session(session)
            except SessionConflict:
                return await self.repository.get_session_for_user(
                    session.user_id, session.id
                )
        return session

    async def _get_session_with_ownership_check(
        self, session_id: str, user_id: str
    ) -> VivaSession:
        """Read only the requesting user's session and reconcile any elapsed expiry."""
        session = await self.repository.get_session_for_user(user_id, session_id)
        return await self._reconcile_expired_session(session)

    @staticmethod
    def _completion_response(session: VivaSession) -> dict:
        """Confirm the saved conclusion; reject attempts to conclude abandoned sessions."""
        if session.status != "completed":
            raise SessionConflict("Session is no longer active")
        return {"status": "completed"}

    async def conclude_viva_session(
        self, viva_session_id: str, transcript: Transcript, user_id: str
    ) -> dict:
        """Save the finished conversation once; the feedback is written from it later.

        Two writes, in an order that works for any transcript store:
        1. Save the transcript. The store keeps the first one, so a retry or a
           racing duplicate reuses it.
        2. Complete the session with a conditional update.
        If step 2 loses (abandoned or expired meanwhile), the saved transcript
        is left on an unfinished session; deleting the session removes it.
        A late conclusion cannot revive an abandoned or expired session.
        """
        session = await self._get_session_with_ownership_check(viva_session_id, user_id)
        if session.status != "in_progress":
            return self._completion_response(session)
        await self._transcript_store().save(user_id, viva_session_id, transcript)
        session.status = "completed"
        session.ended_at = utc_now()
        try:
            await self.repository.update_session(session)
        except SessionConflict:
            session = await self.repository.get_session_for_user(
                user_id, viva_session_id
            )
        return self._completion_response(session)

    async def abandon_viva_session(self, session_id: str, user_id: str) -> dict:
        """End an active viva without overwriting a concurrent completion or prior abandonment."""
        session = await self._get_session_with_ownership_check(session_id, user_id)
        if session.status == "in_progress":
            session.status = "abandoned"
            session.ended_at = utc_now()
            try:
                await self.repository.update_session(session)
            except SessionConflict:
                session = await self.repository.get_session_for_user(
                    user_id, session_id
                )
        return {"status": session.status}

    async def get_viva_session_details(self, session_id: str, user_id: str) -> dict:
        """Return the owned session after reconciling any expired active session."""
        session = await self._get_session_with_ownership_check(session_id, user_id)
        # Only a concluded viva has a transcript item; skip the read otherwise.
        transcript = (
            await self._transcript_store().get(user_id, session_id)
            if session.status == "completed"
            else None
        )
        return {
            "viva_session_id": session.id,
            **session.model_dump(
                include={
                    "student_name",
                    "title",
                    "topic",
                    "class_level",
                    "language",
                    "started_at",
                    "ended_at",
                    "status",
                    "feedback",
                }
            ),
            "transcript": transcript,
        }

    async def get_user_history(
        self, user_id: str, limit: int = 20, cursor: str | None = None
    ) -> dict:
        """Page through owned sessions, reconciling expiry only for records being returned."""
        sessions, next_cursor = await self.repository.list_sessions_for_user(
            user_id, limit, cursor
        )
        history = []
        for session in sessions:
            session = await self._reconcile_expired_session(session)
            history.append(
                {
                    "viva_session_id": session.id,
                    **session.model_dump(
                        include={
                            "title",
                            "topic",
                            "class_level",
                            "started_at",
                            "session_type",
                            "status",
                        }
                    ),
                }
            )
        return {"sessions": history, "next_cursor": next_cursor}

    async def rename_session(
        self, session_id: str, new_title: str, user_id: str
    ) -> dict:
        """Change the display title while preserving the original assessment topic."""
        session = await self._get_session_with_ownership_check(session_id, user_id)
        session.title = new_title
        await self.repository.update_session(session)
        return {"status": "success", "message": "Session renamed successfully"}

    async def _forget(self, session: VivaSession) -> None:
        """Remove what this viva taught memory, even when memory is switched off."""
        chapter = stored_chapter(session.curriculum_selection)
        if self.memory is None or chapter is None:
            return
        await self.memory.forget(session.user_id, "viva", session.id, chapter)

    async def delete_session(self, session_id: str, user_id: str) -> dict:
        """Verify ownership before removing the session, its saved report and
        what memory learned from it."""
        session = await self.repository.get_session_for_user(user_id, session_id)
        # While the session still exists, so a failure here can be retried.
        await self._forget(session)
        # Transcript first: a failure part-way can leave a session without its
        # transcript, but never a child's transcript without its session.
        await self._transcript_store().delete(user_id, session_id)
        await self.repository.delete_session(session)
        # A report may have been recorded since the first pass. None can be now:
        # memory refuses evidence from a session that is gone.
        try:
            await self._forget(session)
        except Exception as error:
            logger.error(
                "event=learner_memory_forget_failed error_type=%s",
                type(error).__name__,
            )
        return {"status": "success", "message": "Session deleted successfully"}
