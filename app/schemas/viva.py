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

from app.curriculum.models import DEFAULT_TRACK, Track
from app.db.models import SESSION_ID_PATTERN
from app.domain import curriculum as curriculum_domain
from app.domain.viva_language import DEFAULT_VIVA_LANGUAGE, VivaLanguage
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
    # A track is chosen with curriculum_scope, where the server checks every
    # topic against it. This shape names its own topics, so it cannot set one.
    track: None = None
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


CustomTopic = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]


class ScopeChapter(BaseModel):
    """One chapter by ID; no picks means the whole chapter."""

    model_config = ConfigDict(extra="forbid")
    id: CurriculumId
    topic_ids: list[CurriculumId] = Field(default_factory=list, max_length=100)
    custom_topics: list[CustomTopic] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def unique_single_line_picks(self):
        if len(set(self.topic_ids)) != len(self.topic_ids):
            raise ValueError("Topic IDs must be unique within a chapter")
        folded = [name.casefold() for name in self.custom_topics]
        if len(set(folded)) != len(folded) or any(
            ord(c) < 32 or ord(c) == 127 for name in self.custom_topics for c in name
        ):
            raise ValueError("Custom topics must be unique single lines")
        return self


class CurriculumScopeRequest(BaseModel):
    """What to be examined on, as catalog IDs. The server supplies every name.

    Several chapters are whole chapters: the server draws a spread of topics
    that fits the viva. Picking topics is a single-chapter choice.
    """

    model_config = ConfigDict(extra="forbid")
    subject_id: CurriculumId
    track: Track = DEFAULT_TRACK
    chapters: list[ScopeChapter] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def coherent_chapters(self):
        if len({chapter.id for chapter in self.chapters}) != len(self.chapters):
            raise ValueError("Chapter IDs must be unique")
        if len(self.chapters) > 1 and any(
            chapter.topic_ids or chapter.custom_topics for chapter in self.chapters
        ):
            raise ValueError("Pick topics only when one chapter is selected")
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
    # The current shape: IDs only, resolved against the server's catalog.
    # curriculum_selection (names from the client) stays for released apps.
    curriculum_scope: CurriculumScopeRequest | None = None
    # The language the examiner leads in. Optional so clients released before
    # the picker keep getting English.
    language: VivaLanguage = DEFAULT_VIVA_LANGUAGE
    # Set by the server from the student's profile; any value a client sends
    # is replaced before the examiner sees it.
    board: str | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_selection_class(self):
        """Require one chapter and one consistent class so the examiner gets a single scope."""
        if self.curriculum_scope is not None:
            if self.curriculum_selection is not None:
                raise ValueError(
                    "Send curriculum_scope or curriculum_selection, not both"
                )
            if self.class_level not in {str(level) for level in range(5, 13)}:
                raise ValueError("Class level must be between 5 and 12")
            return self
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


class AssignmentStartRequest(BaseModel):
    """A set viva fixes the scope; the student still picks the language."""

    model_config = ConfigDict(extra="forbid")
    language: VivaLanguage = DEFAULT_VIVA_LANGUAGE


class VivaStartResponse(BaseModel):
    """Connection metadata for the browser; ephemeral credentials must not be persisted."""

    viva_session_id: str
    ephemeral_token: str
    google_model: str
    session_duration_minutes: int
    voice_name: str
    language: VivaLanguage = DEFAULT_VIVA_LANGUAGE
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
    language: VivaLanguage = DEFAULT_VIVA_LANGUAGE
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
