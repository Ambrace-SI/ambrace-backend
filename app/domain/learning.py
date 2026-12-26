"""What a student has shown on each concept of one chapter, and how it is merged.

The record holds a stage per concept on a date and no other text about the
student: no quotes, feedback or transcript.
"""

import datetime
import json
import unicodedata
from typing import Literal

from pydantic import BaseModel, Field

from app.evaluation.contracts import Stage, Support

MAX_CONCEPTS = 40
HISTORY_LENGTH = 5
MAX_SOURCES = 30
MAX_CONCEPT_NAME = 120
SLUG_MAX = 80
PRIOR_MAX_CONCEPTS = 10
PRIOR_MAX_CHARS = 1500

Source = Literal["viva", "chat"]


class ChapterRef(BaseModel, frozen=True):
    subject_id: str
    class_level: int
    chapter_id: str


class Observation(BaseModel):
    source: Source
    source_id: str
    at: datetime.datetime
    stage: Stage
    support: Support


class ConceptLearning(BaseModel):
    key: str
    name: str = Field(max_length=MAX_CONCEPT_NAME)
    # Oldest first.
    history: list[Observation] = Field(min_length=1)


class SourceRef(BaseModel):
    source: Source
    source_id: str
    at: datetime.datetime


class ChapterLearning(BaseModel):
    schema_version: Literal[1] = 1
    class_level: int
    subject_id: str
    subject_name: str
    chapter_id: str
    chapter_name: str
    updated_at: datetime.datetime
    sources: list[SourceRef] = Field(default_factory=list)
    # Sources were dropped at the cap, so their count is a floor from then on.
    sources_trimmed: bool = False
    concepts: dict[str, ConceptLearning] = Field(default_factory=dict)
    # Storage only: a random token set by each write, 0 before the first. Not a
    # counter, so a record deleted and created again never matches a stale reader.
    revision: int = Field(default=0, exclude=True)


class EvidenceFinding(BaseModel):
    concept_key: str
    name: str
    stage: Stage
    support: Support


class LearningEvidence(BaseModel):
    """What one viva or chat showed about a chapter."""

    source: Source
    source_id: str
    at: datetime.datetime
    chapter: ChapterRef
    subject_name: str
    chapter_name: str
    findings: list[EvidenceFinding]


def current(concept: ConceptLearning) -> Observation:
    """The newest observation: where the student is on this concept."""
    return concept.history[-1]


def _order(entry: Observation | SourceRef) -> tuple[datetime.datetime, str, str]:
    """Oldest first, the same way every time when two share a time."""
    return entry.at, entry.source, entry.source_id


def _without_source(
    concepts: dict[str, ConceptLearning], source: Source, source_id: str
) -> dict[str, ConceptLearning]:
    """Every concept without that source's observations, including any left empty."""
    return {
        key: concept.model_copy(
            update={
                "history": [
                    o
                    for o in concept.history
                    if (o.source, o.source_id) != (source, source_id)
                ]
            }
        )
        for key, concept in concepts.items()
    }


def _other_sources(
    sources: list[SourceRef], source: Source, source_id: str
) -> list[SourceRef]:
    return [s for s in sources if (s.source, s.source_id) != (source, source_id)]


def merge_evidence(
    record: ChapterLearning | None, evidence: LearningEvidence, now: datetime.datetime
) -> ChapterLearning:
    """The record with this evidence in it, replacing anything its source said before."""
    if record is None:
        record = ChapterLearning(
            class_level=evidence.chapter.class_level,
            subject_id=evidence.chapter.subject_id,
            subject_name=evidence.subject_name,
            chapter_id=evidence.chapter.chapter_id,
            chapter_name=evidence.chapter_name,
            updated_at=now,
        )
    source, source_id = evidence.source, evidence.source_id
    concepts = _without_source(record.concepts, source, source_id)

    added: set[str] = set()
    for finding in evidence.findings:
        key = finding.concept_key
        if key in added:
            continue
        added.add(key)
        concept = concepts.get(key)
        observation = Observation(
            source=source,
            source_id=source_id,
            at=evidence.at,
            stage=finding.stage,
            support=finding.support,
        )
        earlier = concept.history if concept else []
        concepts[key] = ConceptLearning(
            key=key,
            name=concept.name if concept else finding.name[:MAX_CONCEPT_NAME],
            history=sorted([*earlier, observation], key=_order)[-HISTORY_LENGTH:],
        )

    concepts = {key: concept for key, concept in concepts.items() if concept.history}
    while len(concepts) > MAX_CONCEPTS:
        # The key breaks ties, so recording the same evidence again drops the same one.
        del concepts[min(concepts, key=lambda key: (current(concepts[key]).at, key))]

    sources = sorted(
        [
            *_other_sources(record.sources, source, source_id),
            SourceRef(source=source, source_id=source_id, at=evidence.at),
        ],
        key=_order,
    )
    return record.model_copy(
        update={
            "subject_name": evidence.subject_name,
            "chapter_name": evidence.chapter_name,
            "updated_at": now,
            "sources": sources[-MAX_SOURCES:],
            "sources_trimmed": record.sources_trimmed or len(sources) > MAX_SOURCES,
            "concepts": concepts,
        }
    )


def forget_source(
    record: ChapterLearning, source: Source, source_id: str
) -> ChapterLearning | None:
    """The record without anything from that source, or None if nothing is left.

    Every history is searched: `sources` is capped, so it may no longer list
    one whose observations remain.
    """
    concepts = {
        key: concept
        for key, concept in _without_source(record.concepts, source, source_id).items()
        if concept.history
    }
    if not concepts:
        return None
    return record.model_copy(
        update={
            "sources": _other_sources(record.sources, source, source_id),
            "concepts": concepts,
        }
    )


def concept_slug(name: str) -> str:
    """The name as a key, in any script. Empty when it has no letter or digit."""
    text = unicodedata.normalize("NFC", name).casefold()
    # Marks are kept: without them Devanagari names lose their vowel signs.
    kept = "".join(
        ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
        for ch in text
    )
    return "-".join(kept.split())[:SLUG_MAX]


def resolve_keys(
    findings: list[tuple[str | None, str, bool]], offered: set[str]
) -> list[str | None]:
    """The key to store for each (returned key, name, staged) finding, in order."""
    keys: list[str | None] = []
    for returned_key, name, staged in findings:
        key = None
        if staged:
            if returned_key in offered:
                key = returned_key
            elif slug := concept_slug(name):
                key = f"c-{slug}"
        keys.append(None if key in keys else key)
    return keys


def dropped_as_padding(
    returned_key: str | None, staged: bool, offered: set[str]
) -> bool:
    """A remembered concept the report lists although it was not tested."""
    return not staged and returned_key in offered


def _newest_first(record: ChapterLearning) -> list[ConceptLearning]:
    return sorted(record.concepts.values(), key=lambda c: current(c).at, reverse=True)


def known_concepts(record: ChapterLearning | None) -> list[tuple[str, str]]:
    """(key, name) of every remembered concept, newest first."""
    if record is None:
        return []
    return [(c.key, c.name) for c in _newest_first(record)]


def previous_stages(
    record: ChapterLearning | None,
    keys: list[str],
    source_id: str,
    before: datetime.datetime,
) -> dict[str, Stage]:
    """Where the student was on each key before this viva, if anywhere."""
    if record is None:
        return {}
    stages: dict[str, Stage] = {}
    for key in keys:
        concept = record.concepts.get(key)
        for observation in reversed(concept.history if concept else []):
            if observation.at < before and observation.source_id != source_id:
                stages[key] = observation.stage
                break
    return stages


def prior_learning_block(
    record: ChapterLearning | None, now: datetime.datetime
) -> dict[str, object] | None:
    """What the examiner prompt is told about earlier vivas on this chapter."""
    if record is None or not record.concepts:
        return None

    def days_ago(at: datetime.datetime) -> int:
        return max(0, (now - at).days)

    newest = _newest_first(record)
    weak = [c for c in newest if current(c).stage in ("starting", "building")]
    strong = [
        c for c in reversed(newest) if current(c).stage in ("secure", "extending")
    ]
    concepts = [
        {
            "concept": c.name,
            "stage": current(c).stage,
            "support": current(c).support,
            "days_ago": days_ago(current(c).at),
        }
        for c in (weak + strong)[:PRIOR_MAX_CONCEPTS]
    ]
    block: dict[str, object] = {
        "vivas_on_this_chapter": len(record.sources),
        # The cap on `sources` means deletions can empty it while concepts remain.
        "last_viva_days_ago": days_ago(
            max((s.at for s in record.sources), default=current(newest[0]).at)
        ),
        "concepts": concepts,
    }
    # Measured escaped, as the prompt serialises it.
    while concepts and len(json.dumps(block, ensure_ascii=True)) > PRIOR_MAX_CHARS:
        concepts.pop()
    return block if concepts else None
