"""What the evaluation agent reads and writes, independent of any voice or model provider.

`Transcript` is the seam to the live session: Gemini Live captions today, a
LiveKit pipeline with another speech-to-text model later. Whatever produces
the conversation only has to produce these turns.
"""

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

MAX_TRANSCRIPT_BYTES = 65536
MAX_TURNS = 400

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# Deliberately no pattern: grounding reports a ref that does not exist, so a
# model writing "turn 2" gets a repair pass instead of failing to parse.
TurnRef = Annotated[str, StringConstraints(strip_whitespace=True)]


def keep_first(limit: int) -> BeforeValidator:
    """For model-written lists: extra items are dropped rather than failing the report.

    Item limits are not sent to the model (nested limits make Gemini reject the
    schema), so the prompt asks for "up to N" and this enforces it.
    """

    def trim(value: Any) -> Any:
        return value[:limit] if isinstance(value, list) else value

    return BeforeValidator(trim)


Support = Literal["independent", "after_hint", "explained_to_them"]
# Where the student is on one concept, as a growth stage rather than a mark.
# Loosely follows the SOLO taxonomy: starting (a gap or misconception that
# stayed), building (some pieces, or right only with help), secure (explains
# it correctly and independently), extending (applies it to a new situation).
# The stage describes the evidence on one concept, never the student.
Stage = Literal["starting", "building", "secure", "extending"]
STAGES: tuple[Stage, ...] = ("starting", "building", "secure", "extending")


# --- Input ------------------------------------------------------------------


class Turn(BaseModel):
    """One final (not interim) utterance, as transcribed."""

    model_config = ConfigDict(extra="forbid")
    speaker: Literal["examiner", "student"]
    text: Annotated[Text, StringConstraints(max_length=2000)]
    at_ms: int | None = Field(default=None, ge=0)


class Transcript(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Which pipeline produced the turns, e.g. "gemini-live-v1", so reports can
    # be compared across speech-to-text providers.
    source: Annotated[Text, StringConstraints(max_length=64)]
    turns: list[Turn] = Field(max_length=MAX_TURNS)

    @field_validator("turns")
    @classmethod
    def bounded_size(cls, turns: list[Turn]) -> list[Turn]:
        """Bound UTF-8 bytes, not characters: Hindi text is three bytes a character."""
        size = sum(len(turn.text.encode("utf-8")) for turn in turns)
        if size > MAX_TRANSCRIPT_BYTES:
            raise ValueError("Transcript exceeds 64 KiB")
        return turns


class KnownConcept(BaseModel):
    """An idea the student met in an earlier viva: its stable key and name, no stage."""

    key: str
    name: str


class EvaluationInput(BaseModel):
    """A finished viva: its transcript and the scope the examiner was given."""

    transcript: Transcript
    class_level: int = Field(ge=1, le=12)
    topic: Text
    # Whatever the student's profile says, e.g. "CBSE", "ICSE", a state board.
    # Free text: the agent hardcodes no board or textbook.
    board: Annotated[str, StringConstraints(max_length=64)] | None = None
    subject: str | None = None
    chapter: str | None = None
    # Topics chosen from the catalogue; empty means the whole chapter.
    topics: list[str] = Field(default_factory=list)
    # Topics the student typed themself, which may fall outside the syllabus.
    custom_topics: list[str] = Field(default_factory=list)
    known_concepts: list[KnownConcept] = Field(default_factory=list)
    # Used only to redact the name from the transcript; never sent to a model.
    student_name: str | None = None


# --- Evidence -----------------------------------------------------------------


class Exchange(BaseModel):
    """One question and the student's answer to it, as the evidence for the report."""

    concept: Text
    question_pattern: Literal[
        "foundation",
        "mechanism",
        "changed_condition",
        "application",
        "misconception_challenge",
        "comparison",
        "justification",
        "counterexample",
        "reflection",
        "other",
    ]
    question_turn: TurnRef
    answer_turns: Annotated[list[TurnRef], keep_first(6)]
    student_quote: Annotated[Text, StringConstraints(max_length=300)] = Field(
        description="Short words copied exactly from the student's answer turns."
    )
    outcome: Literal["correct", "partly_correct", "misconception", "no_answer"]
    support: Support
    misconception: str | None = None
    self_corrected: bool = False
    note: Annotated[Text, StringConstraints(max_length=400)]


# --- Report -------------------------------------------------------------------


class ConceptFinding(BaseModel):
    concept: Text
    # None when the concept was in scope but not really tested.
    stage: Stage | None
    support: Support
    evidence: Annotated[Text, StringConstraints(max_length=600)]
    turn_refs: Annotated[list[TurnRef], keep_first(8)] = Field(default_factory=list)
    # Set by the model only to a key it was offered; code checks and may replace it.
    concept_key: str | None = None


class EvidencedPoint(BaseModel):
    point: Annotated[Text, StringConstraints(max_length=600)]
    turn_refs: Annotated[list[TurnRef], keep_first(8)]


class GapPoint(EvidencedPoint):
    misconception: str | None = None


class NextStep(BaseModel):
    action: Annotated[Text, StringConstraints(max_length=600)]
    # A check the student can do alone: only the student reads the report.
    how_to_check: Annotated[Text, StringConstraints(max_length=400)]


class ReportDraft(BaseModel):
    """The report as the model writes it, for the student alone. No score."""

    overview: Annotated[Text, StringConstraints(max_length=1500)]
    # The single most useful thing to work on next: one goal, not a list.
    next_goal: Annotated[Text, StringConstraints(max_length=300)]
    concepts: Annotated[list[ConceptFinding], keep_first(6)]
    strengths: Annotated[list[EvidencedPoint], keep_first(4)]
    areas_to_work_on: Annotated[list[GapPoint], keep_first(4)]
    next_steps: Annotated[list[NextStep], keep_first(3)]
    coverage_note: Annotated[Text, StringConstraints(max_length=600)]


class Assessment(BaseModel):
    """The model's one answer: the evidence first, then the report written from it.

    The order is the method: the model records what the student said before
    it writes about it. Code then checks both against the transcript
    (`grounding.py`), so neither is trusted as written.
    """

    evidence: Annotated[list[Exchange], keep_first(20)]
    report: ReportDraft


class StageCounts(BaseModel):
    """How many concepts reached each stage: the report's progress indicator.

    Counted in code from the concept findings, never written by the model, so
    the indicator always agrees with the evidence shown beneath it.
    """

    starting: int = 0
    building: int = 0
    secure: int = 0
    extending: int = 0

    @classmethod
    def of(cls, concepts: list[ConceptFinding]) -> "StageCounts":
        return cls(
            **{stage: sum(c.stage == stage for c in concepts) for stage in STAGES}
        )


REPORT_SCHEMA_VERSION: Literal[1] = 1


class VivaReport(ReportDraft):
    """A stored report. Its shape changes only by the rules below, or it is versioned.

    - Add fields only as optional, with a default.
    - Fixed sets of values (stages, statuses) may gain values, never lose them.
    - Never rename or remove a field, or change what one means. If that is
      unavoidable, bump `schema_version` and convert older reports where they
      are read (`app/db/models.py`), so stored reports are never rewritten or lost.
    """

    # Missing on a stored report means 1. A Literal, not an int, so code that
    # predates a newer version treats it as unreadable instead of misreading it.
    schema_version: Literal[1] = REPORT_SCHEMA_VERSION
    evidence_status: Literal["assessed", "insufficient_evidence"]
    progress: StageCounts
    # e.g. "google_genai:gemini-3.8-flash:prompt-v1", so reports from different
    # models and prompt versions can be told apart and compared.
    generator_id: str
    # Written by code, never by the model: the stage each keyed concept showed
    # before this viva.
    previous_stages: dict[str, Stage] | None = None
