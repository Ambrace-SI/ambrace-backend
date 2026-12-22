from app.curriculum import catalog, planner
from app.domain.curriculum import CurriculumSelection, SelectedChapter, SelectedTopic

CELL = "ch-02-cell-the-building-block-of-life"


def chosen(subject, chapter_id, topics=()):
    chapter = subject.chapter(chapter_id)
    return CurriculumSelection(
        class_level=9,
        subject_id=subject.id,
        subject_name=subject.name,
        chapters=[
            SelectedChapter(id=chapter.id, name=chapter.name, topics=list(topics))
        ],
    )


def science():
    subject = catalog.subject(9, "science")
    assert subject is not None and subject.topics_complete
    return subject


def test_budget_is_half_the_minimum_questions_and_at_least_three():
    assert [planner.topic_budget(n) for n in (6, 12, 18, 2)] == [3, 6, 9, 3]


def test_picked_topics_are_never_drawn_over():
    picks = [
        SelectedTopic(id="nucleus", name="Nucleus"),
        SelectedTopic(id="custom-topic-1", name="Stem cells"),
    ]
    selection = chosen(science(), CELL, picks)
    assert planner.draw_topics(selection, science(), budget=1) == selection


def test_a_whole_chapter_gets_a_few_of_its_active_topics_in_catalog_order():
    subject = science()
    active = [t.id for t in subject.chapter(CELL).active_topics]
    assert len(active) > 3

    [planned] = planner.draw_topics(chosen(subject, CELL), subject, 3).chapters

    drawn = [t.id for t in planned.topics]
    assert len(drawn) == 3
    assert drawn == [topic_id for topic_id in active if topic_id in drawn]


def test_a_chapter_with_fewer_topics_than_the_budget_keeps_them_all():
    subject = science()
    active = [t.id for t in subject.chapter(CELL).active_topics]
    [planned] = planner.draw_topics(chosen(subject, CELL), subject, 99).chapters
    assert [t.id for t in planned.topics] == active


def test_incomplete_topic_lists_never_narrow_a_chapter():
    """Until a subject's real topics are imported, a chapter means the chapter."""
    subject = science().model_copy(update={"topics_complete": False})
    selection = chosen(subject, CELL)
    assert planner.draw_topics(selection, subject, 3) == selection
