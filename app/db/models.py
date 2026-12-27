"""Session domain values, independent of the persistence provider."""

import datetime
import logging
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)

from app.domain.curriculum import CurriculumSelection
from app.domain.viva_language import DEFAULT_VIVA_LANGUAGE, VivaLanguage
from app.evaluation.contracts import VivaReport

logger = logging.getLogger(__name__)

SESSION_ID_PATTERN = r"^[0-9]{20}-[a-f0-9]{32}$"


def _unreadable_as_absent(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    try:
        return handler(value)
    except ValidationError:
        version = value.get("schema_version") if isinstance(value, dict) else None
        # The version only: the validation error would quote the student's report.
        logger.warning(
            "event=viva_feedback_unreadable schema_version=%s",
            version if isinstance(version, int) else "none",
        )
        return None


# Stored feedback, read tolerantly. A report from an older schema version is
# converted here when one exists (see VivaReport). Feedback that still cannot
# be read (written before AMBRACE-91, with a score) counts as no feedback and
# is logged, so one old item cannot break a page that lists many.
ReadableFeedback = Annotated[VivaReport | None, WrapValidator(_unreadable_as_absent)]


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def new_session_id(created_at: datetime.datetime) -> str:
    """Order history by UTC creation time without paying for a secondary index.

    The random suffix avoids collisions between workers at the same instant;
    equal timestamps have arbitrary suffix order. Clients must treat IDs as opaque.
    """
    return f"{created_at.astimezone(datetime.UTC):%Y%m%d%H%M%S%f}-{uuid4().hex}"


class AssignmentRef(BaseModel):
    """The viva a teacher or parent set, when a session was started from one."""

    group_id: str
    assignment_id: str


class VivaSession(BaseModel):
    """Persisted session aggregate; expires_at ends activity, not data retention."""

    id: str = Field(default_factory=lambda: new_session_id(utc_now()))
    user_id: str
    student_name: str
    title: str
    topic: str
    class_level: str
    session_type: str = "viva"
    curriculum_selection: CurriculumSelection | None = Field(
        default=None,
        validation_alias=AliasChoices("curriculum_selection", "curriculum_context"),
    )
    started_at: datetime.datetime = Field(default_factory=utc_now)
    updated_at: datetime.datetime = Field(default_factory=utc_now)
    ended_at: datetime.datetime | None = None
    expires_at: datetime.datetime | None = None
    status: Literal["in_progress", "completed", "abandoned"] = "in_progress"
    assignment: AssignmentRef | None = None
    # The student's board when the viva started, from their profile, e.g. "CBSE".
    board: str | None = None
    language: VivaLanguage = DEFAULT_VIVA_LANGUAGE
    # Written by the evaluation agent from the transcript after the viva ends.
    feedback: ReadableFeedback = None
    # While in the future, the feedback is queued for or being written by the worker.
    feedback_lease_until: datetime.datetime | None = None
    # When the worker's last attempt to write the feedback failed.
    feedback_failed_at: datetime.datetime | None = None
    revision: int = 0
