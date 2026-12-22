"""Choose which topics a whole-chapter viva covers.

A short viva cannot cover a whole chapter: the examiner gives every idea at
least two questions, so a viva has room for about half its minimum question
count. A whole chapter is therefore narrowed to a few of its topics, and that
plan is what the examiner and the report both read.
"""

import random

from app.curriculum.models import Subject
from app.domain.curriculum import CurriculumSelection, SelectedChapter, SelectedTopic

MIN_TOPIC_BUDGET = 3


def topic_budget(min_questions: int) -> int:
    """How many ideas fit: two questions each, and never fewer than three."""
    return max(MIN_TOPIC_BUDGET, min_questions // 2)


def draw_topics(
    selection: CurriculumSelection, subject: Subject, budget: int
) -> CurriculumSelection:
    """Give a whole-chapter selection up to `budget` of the chapter's topics.

    Topics someone picked are a decision and are kept as they are. A subject
    whose topic lists are not complete yet keeps the chapter whole.
    """
    chosen = selection.chapters[0]
    source = subject.chapter(chosen.id)
    if chosen.topics or source is None or not subject.topics_complete:
        return selection
    pool = source.active_topics
    # Catalog order reads naturally to the examiner and in the report.
    drawn = sorted(random.sample(range(len(pool)), min(budget, len(pool))))
    topics = [SelectedTopic(id=pool[i].id, name=pool[i].name) for i in drawn]
    return selection.model_copy(
        update={
            "chapters": [SelectedChapter(id=chosen.id, name=chosen.name, topics=topics)]
        }
    )
