import random

from app.curriculum import catalog, planner
from app.curriculum.models import Book, Chapter, Subject, Topic
from app.domain.curriculum import CurriculumSelection, SelectedChapter, SelectedTopic


def selection(class_level: int, subject_id: str, chapter_ids=None, topics=None):
    """A stored selection for catalog chapters; `topics` maps chapter ID to picks."""
    subject = catalog.subject(class_level, subject_id)
    assert subject is not None
    # As it will be once the real NCERT topics are imported for the subject.
    subject = subject.model_copy(update={"topics_complete": True})
    chapters = [
        c for c in subject.chapters if chapter_ids is None or c.id in chapter_ids
    ]
    return subject, CurriculumSelection(
        class_level=class_level,
        subject_id=subject.id,
        subject_name=subject.name,
        chapters=[
            SelectedChapter(id=c.id, name=c.name, topics=(topics or {}).get(c.id, []))
            for c in chapters
        ],
    )


def plan(subject, chosen, budget, seed=7, track="ncert"):
    return planner.plan_topics(chosen, subject, track, budget, random.Random(seed))


def test_budget_is_half_the_minimum_questions_and_at_least_three():
    assert [planner.topic_budget(n) for n in (6, 12, 18, 2)] == [3, 6, 9, 3]


def test_hand_picked_topics_are_never_sampled_away():
    picks = [
        SelectedTopic(id="types-of-sets", name="Types of sets"),
        SelectedTopic(id="venn-diagrams", name="Venn diagrams"),
        SelectedTopic(id="custom-topic-1", name="Power set"),
    ]
    subject, chosen = selection(
        11, "mathematics", {"ch-01-sets"}, {"ch-01-sets": picks}
    )
    assert plan(subject, chosen, budget=1).chapters[0].topics == picks


def test_small_scope_keeps_every_topic():
    subject, chosen = selection(11, "mathematics", {"ch-01-sets"})
    planned = plan(subject, chosen, budget=3)
    assert [t.id for t in planned.chapters[0].topics] == [
        "types-of-sets",
        "set-operations",
        "venn-diagrams",
    ]


def test_large_scope_takes_one_topic_per_chapter():
    subject, chosen = selection(11, "mathematics")
    planned = plan(subject, chosen, budget=3)
    order = [c.id for c in subject.chapters]
    planned_ids = [c.id for c in planned.chapters]
    assert len(planned_ids) == 3
    assert all(len(c.topics) == 1 for c in planned.chapters)
    assert planned_ids == sorted(planned_ids, key=order.index)
    for chapter in planned.chapters:
        source = subject.chapter(chapter.id)
        assert source is not None
        assert chapter.topics[0].id in {t.id for t in source.topics}


def test_same_seed_gives_same_plan_and_seeds_vary_the_plan():
    subject, chosen = selection(11, "mathematics")
    assert plan(subject, chosen, 3, seed=1) == plan(subject, chosen, 3, seed=1)
    plans = {
        tuple(c.id for c in plan(subject, chosen, 3, seed=s).chapters)
        for s in range(10)
    }
    assert len(plans) > 1


def test_chapters_without_topics_in_the_track_become_whole_chapters():
    subject, chosen = selection(10, "english-language-and-literature")
    chosen.chapters = chosen.chapters[:5]
    # Every catalog topic is in the ncert track only.
    planned = plan(subject, chosen, budget=3, track="olympiad")
    assert len(planned.chapters) == 3
    assert all(c.topics == [] for c in planned.chapters)
    assert {c.id for c in planned.chapters} <= {c.id for c in chosen.chapters}


def test_track_filters_topics():
    subject = Subject(
        id="science",
        name="Science",
        status="ready",
        topics_complete=True,
        books=(
            Book(
                id="main",
                name="Science",
                chapters=(
                    Chapter(
                        id="ch-01-motion",
                        name="Motion",
                        number=1,
                        topics=(
                            Topic(id="speed", name="Speed"),
                            Topic(
                                id="relative-motion",
                                name="Relative motion",
                                tracks=("olympiad",),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    chosen = CurriculumSelection(
        class_level=9,
        subject_id="science",
        subject_name="Science",
        chapters=[SelectedChapter(id="ch-01-motion", name="Motion")],
    )
    names = lambda track: [  # noqa: E731
        t.id for t in plan(subject, chosen, 3, track=track).chapters[0].topics
    ]
    assert names("ncert") == ["speed"]
    assert names("olympiad") == ["relative-motion"]


def test_track_is_recorded_on_the_selection():
    subject, chosen = selection(11, "mathematics", {"ch-01-sets"})
    assert plan(subject, chosen, 3).track == "ncert"
    picked = chosen.model_copy(deep=True)
    picked.chapters[0].topics = [
        SelectedTopic(id="venn-diagrams", name="Venn diagrams")
    ]
    assert plan(subject, picked, 3, track="olympiad").track == "olympiad"


def test_a_track_with_no_topics_to_bound_it_falls_back_to_ncert():
    """A deeper track is only safe with its topics listed: with none, the
    examiner would be told to go deeper on a whole chapter."""
    subject, chosen = selection(11, "mathematics", {"ch-01-sets"})
    planned = plan(subject, chosen, 3, track="olympiad")
    assert planned.chapters[0].topics == []
    assert planned.track == "ncert"


def test_incomplete_topic_lists_never_narrow_a_chapter():
    """Until a subject's real topics are imported, a chapter means the chapter."""
    subject = catalog.subject(11, "mathematics")
    assert subject is not None and not subject.topics_complete
    _, one = selection(11, "mathematics", {"ch-01-sets"})
    assert plan(subject, one, budget=3).chapters[0].topics == []
    _, many = selection(11, "mathematics")
    planned = plan(subject, many, budget=3)
    assert len(planned.chapters) == 3
    assert all(chapter.topics == [] for chapter in planned.chapters)


def test_a_plan_is_never_empty():
    subject, chosen = selection(11, "mathematics")
    assert len(plan(subject, chosen, budget=0).chapters) == 1
