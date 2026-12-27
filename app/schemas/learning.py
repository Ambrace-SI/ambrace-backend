"""Response shapes for what a student has shown so far (GET /api/v1/me/learning).

No source id is among them: it names a viva session.
"""

import datetime

from pydantic import BaseModel

from app.domain.learning import MAX_SOURCES, ChapterLearning, ConceptLearning, current
from app.evaluation.contracts import Stage, Support


class StageSeen(BaseModel):
    at: datetime.datetime
    stage: Stage
    support: Support


class ConceptProgress(BaseModel):
    key: str
    name: str
    stage: Stage
    support: Support
    last_seen_at: datetime.datetime
    # Oldest first.
    history: list[StageSeen]


class ChapterProgress(BaseModel):
    class_level: int
    subject_id: str
    subject_name: str
    chapter_id: str
    chapter_name: str
    viva_count: int
    # True when `viva_count` is a floor: the record reached the most it can list.
    viva_count_is_capped: bool
    last_viva_at: datetime.datetime | None
    # Most recently seen first.
    concepts: list[ConceptProgress]


class LearningResponse(BaseModel):
    # Most recent viva first.
    chapters: list[ChapterProgress]


def _concept_progress(concept: ConceptLearning) -> ConceptProgress:
    latest = current(concept)
    return ConceptProgress(
        key=concept.key,
        name=concept.name,
        stage=latest.stage,
        support=latest.support,
        last_seen_at=latest.at,
        history=[
            StageSeen(at=o.at, stage=o.stage, support=o.support)
            for o in concept.history
        ],
    )


def chapter_progress(record: ChapterLearning) -> ChapterProgress:
    concepts = sorted(
        record.concepts.values(), key=lambda c: current(c).at, reverse=True
    )
    return ChapterProgress(
        class_level=record.class_level,
        subject_id=record.subject_id,
        subject_name=record.subject_name,
        chapter_id=record.chapter_id,
        chapter_name=record.chapter_name,
        viva_count=len(record.sources),
        viva_count_is_capped=record.sources_trimmed
        or len(record.sources) >= MAX_SOURCES,
        last_viva_at=max((s.at for s in record.sources), default=None),
        concepts=[_concept_progress(c) for c in concepts],
    )
