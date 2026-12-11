"""
This module defines the Pydantic schemas for the API.
These schemas act as the data contracts for API requests and responses.
"""

import datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from app.db.models import SESSION_ID_PATTERN
from app.domain import curriculum as curriculum_domain
from app.evaluation.contracts import Transcript, VivaReport

SessionId = Annotated[str, StringConstraints(pattern=SESSION_ID_PATTERN, max_length=53)]


# == Viva Start Schemas ==


CurriculumId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=160,
        pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
    ),
]
CurriculumLabel = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
]


class SelectedTopic(curriculum_domain.SelectedTopic):
    """One chosen catalog or custom topic; IDs identify choices, names guide questions."""

    model_config = ConfigDict(extra="forbid")
    id: CurriculumId
    name: CurriculumLabel

    @model_validator(mode="after")
    def valid_custom_topic(self):
        """Enforce the UI text limit for custom topics, identified by their reserved ID prefix."""
        if self.id.startswith("custom-topic-") and (
            len(self.name) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in self.name)
        ):
            raise ValueError(
                "Custom topics must be a single line of at most 100 characters"
            )
        return self


class SelectedChapter(curriculum_domain.SelectedChapter):
    """A chapter and its focus topics; an empty list selects the whole chapter."""

    model_config = ConfigDict(extra="forbid")
    id: CurriculumId
    name: CurriculumLabel
    # No chosen topics means the entire chapter, rather than an empty assessment.
    # The API model narrows the domain element type; list invariance is a
    # typing-only concern here, pydantic validates the narrowed type.
    topics: list[SelectedTopic] = Field(  # type: ignore[assignment]
        default_factory=list, max_length=100
    )

    @model_validator(mode="after")
    def unique_topics(self):
        """Reject repeated IDs and case-insensitive custom duplicates; cap custom topics at 20."""
        if len({topic.id for topic in self.topics}) != len(self.topics):
            raise ValueError("Topic IDs must be unique within a chapter")
        custom = [
            topic.name.casefold()
            for topic in self.topics
            if topic.id.startswith("custom-topic-")
        ]
        if len(custom) > 20 or len(set(custom)) != len(custom):
            raise ValueError(
                "Custom topics must be unique, with at most 20 per chapter"
            )
        return self


class CurriculumSelectionRequest(curriculum_domain.CurriculumSelection):
    """Validate request shape without coupling the API to the webapp's catalog.

    Names and optional revision metadata are supplied by the client. They record
    the requested scope, not a server-verified syllabus or textbook edition.
    """

    model_config = ConfigDict(extra="forbid")
    catalog_id: CurriculumId | None = None
    catalog_version: CurriculumId | None = None
    class_level: int = Field(ge=5, le=12, strict=True)
    subject_id: CurriculumId
    subject_name: CurriculumLabel
    chapters: list[SelectedChapter] = Field(  # type: ignore[assignment]
        min_length=1, max_length=100
    )

    @model_validator(mode="after")
    def unique_chapters(self):
        """Keep chapter identities unambiguous when reading or validating a selection."""
        if len({chapter.id for chapter in self.chapters}) != len(self.chapters):
            raise ValueError("Chapter IDs must be unique")
        return self


class VivaStartRequest(BaseModel):
    """
    Request to start a new viva session.

    Note: user_id is NOT included here - it comes from the authenticated
    JWT token to prevent client-side spoofing.
    """

    student_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ] = Field(..., json_schema_extra={"example": "John Doe"})
    topic: str = Field(..., json_schema_extra={"example": "Python Programming"})
    class_level: str = Field(..., json_schema_extra={"example": "12"})
    session_type: str | None = Field(default="viva")
    voice_name: str | None = Field(default="Kore")
    enable_thinking: bool | None = Field(default=True)
    thinking_budget: int | None = Field(default=1024)
    curriculum_selection: CurriculumSelectionRequest | None = None
    # Set by the server from the student's profile; any value a client sends
    # is replaced before the examiner sees it.
    board: str | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_selection_class(self):
        """Require one chapter and one consistent class so the examiner gets a single scope."""
        # Stored selections can contain more chapters; each new viva accepts one.
        if (
            isinstance(self.curriculum_selection, CurriculumSelectionRequest)
            and len(self.curriculum_selection.chapters) != 1
        ):
            raise ValueError("Select exactly one chapter for a viva")
        if self.curriculum_selection and self.class_level != str(
            self.curriculum_selection.class_level
        ):
            raise ValueError("Class level must match the curriculum selection")
        if self.curriculum_selection:
            # Keep history titles aligned with the same client-supplied scope
            # used by the prompt, instead of a competing free-text topic.
            chapter = self.curriculum_selection.chapters[0]
            self.topic = chapter.name + (
                ": " + ", ".join(t.name for t in chapter.topics)
                if chapter.topics
                else ""
            )
        return self


class VivaStartResponse(BaseModel):
    """Connection metadata for the browser; ephemeral credentials must not be persisted."""

    viva_session_id: str
    ephemeral_token: str
    google_model: str
    session_duration_minutes: int
    voice_name: str
    google_api_version: str = "v1beta"
    token_expires_at: datetime.datetime | None = None
    new_session_expires_at: datetime.datetime | None = None
    session_deadline_at: datetime.datetime | None = None
    session_resumption_enabled: bool = False
    vad_profile: str | None = None


# == Conclude Viva Schemas ==


class ConcludeVivaRequest(BaseModel):
    """The finished conversation. The report is written from it afterwards."""

    model_config = ConfigDict(extra="forbid")
    viva_session_id: SessionId
    transcript: Transcript


class ConcludeVivaResponse(BaseModel):
    """The viva is saved; its feedback follows from POST /viva/{id}/feedback."""

    status: str = "completed"


class FeedbackResponse(BaseModel):
    """The feedback when ready; "pending" means ask again shortly."""

    status: Literal["ready", "pending"]
    feedback: VivaReport | None = None


# == History & Retrieval Schemas ==


class VivaSessionSummary(BaseModel):
    """Compact history entry that omits report contents and connection credentials."""

    viva_session_id: str
    title: str
    topic: str
    class_level: str
    started_at: datetime.datetime
    session_type: str
    status: str


class VivaSessionDetailResponse(BaseModel):
    """Owned session details for the saved report and optional transcript view."""

    viva_session_id: str
    student_name: str
    title: str
    topic: str
    class_level: str
    started_at: datetime.datetime
    ended_at: datetime.datetime | None = None
    status: str
    # None until written; ask POST /viva/{id}/feedback for it.
    feedback: VivaReport | None = None
    transcript: Transcript | None = None


class HistoryResponse(BaseModel):
    """One page of history with an opaque cursor for the next page."""

    sessions: list[VivaSessionSummary]
    next_cursor: str | None = None


class RenameSessionRequest(BaseModel):
    """Request to rename a viva session."""

    new_title: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="New title for the session (1-200 characters)",
    )


class ReportProblemRequest(BaseModel):
    """A student flags something Ambrace said (AMBRACE-114).

    `where` is the live viva or its written report. `at_seconds` is how far
    into the viva it was sent from the live screen, so the reviewer can find
    the moment in the transcript.
    """

    model_config = ConfigDict(extra="forbid")

    reason: Literal["wrong", "inappropriate", "unsafe", "other"]
    where: Literal["live", "report"]
    note: str | None = Field(default=None, max_length=500)
    at_seconds: int | None = Field(default=None, ge=0, le=3600)


class ReportProblemResponse(BaseModel):
    status: Literal["received"] = "received"
