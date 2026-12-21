"""Choose which topics one viva covers.

A short viva cannot cover a whole subject: the examiner gives every idea at
least two questions, so a viva has room for about half its minimum question
count. A wide selection is therefore narrowed to a spread across chapters,
and that plan is what the examiner and the report both read.
"""

import random

from app.curriculum.models import DEFAULT_TRACK, Subject, Track
from app.domain.curriculum import CurriculumSelection, SelectedChapter, SelectedTopic

MIN_TOPIC_BUDGET = 3


def topic_budget(min_questions: int) -> int:
    """How many ideas fit: two questions each, and never fewer than three."""
    return max(MIN_TOPIC_BUDGET, min_questions // 2)


def _candidates(subject: Subject, chapter_id: str, track: Track) -> list[SelectedTopic]:
    """The chapter's topics in this track; none means the chapter is assessed whole."""
    chapter = subject.chapter(chapter_id)
    if not subject.topics_complete or chapter is None or chapter.kind == "text":
        return []
    return [
        SelectedTopic(id=topic.id, name=topic.name)
        for topic in chapter.topics
        if topic.status == "active" and track in topic.tracks
    ]


def plan_topics(
    selection: CurriculumSelection,
    subject: Subject,
    track: Track,
    budget: int,
    rng: random.Random,
) -> CurriculumSelection:
    """Fill whole-chapter selections with catalog topics, narrowed to the budget.

    Topics someone picked by hand are a decision, not a pool: they are kept in
    full. A chapter with no topics in the track, or in a subject whose topics
    are not complete yet, stays a whole chapter and counts as one idea.

    A deeper track is recorded only when the plan lists topics from it. It
    tells the examiner to go deeper on the listed topics, so with none listed
    it would loosen the class boundary with nothing to hold it.
    """
    if any(chapter.topics for chapter in selection.chapters):
        return selection.model_copy(update={"track": track})

    budget = max(1, budget)
    pools = {c.id: _candidates(subject, c.id, track) for c in selection.chapters}
    if sum(max(1, len(pool)) for pool in pools.values()) <= budget:
        picked = pools
    else:
        picked = _spread(pools, budget, rng)
    return selection.model_copy(
        update={
            "track": track if any(picked.values()) else DEFAULT_TRACK,
            "chapters": [
                SelectedChapter(id=c.id, name=c.name, topics=picked[c.id])
                for c in selection.chapters
                if c.id in picked
            ],
        }
    )


def _spread(
    pools: dict[str, list[SelectedTopic]], budget: int, rng: random.Random
) -> dict[str, list[SelectedTopic]]:
    """One idea per chapter in turn, in a random chapter order, until the budget is spent."""
    order = list(pools)
    rng.shuffle(order)
    remaining = {chapter_id: list(pool) for chapter_id, pool in pools.items()}
    picked: dict[str, list[SelectedTopic]] = {}
    taken = 0
    while taken < budget:
        for chapter_id in order:
            if taken == budget:
                break
            pool = remaining[chapter_id]
            if pool:
                picked.setdefault(chapter_id, []).append(
                    pool.pop(rng.randrange(len(pool)))
                )
            elif chapter_id not in picked:
                picked[chapter_id] = []
            else:
                continue
            taken += 1
    # Catalog order reads naturally to the examiner and in the report.
    return {
        chapter_id: [t for t in pools[chapter_id] if t in topics]
        for chapter_id, topics in picked.items()
    }
