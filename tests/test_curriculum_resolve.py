import pytest
from pydantic import ValidationError

from app.curriculum import catalog, resolve
from app.domain.curriculum import CurriculumSelection, SelectedChapter
from app.schemas.viva import CurriculumScopeRequest, VivaStartRequest


def scope(subject_id, chapters, track="ncert"):
    return CurriculumScopeRequest(
        subject_id=subject_id,
        track=track,
        chapters=[
            dict(id=chapter_id, topic_ids=topic_ids, custom_topics=custom)
            for chapter_id, topic_ids, custom in chapters
        ],
    )


def test_ids_resolve_to_catalog_names_and_version():
    selection, subject = resolve.resolve_scope(
        11, scope("mathematics", [("ch-01-sets", ["venn-diagrams"], [])])
    )
    assert subject.id == "mathematics"
    assert selection.class_level == 11
    assert selection.subject_name == "Mathematics"
    assert selection.chapters[0].name == "Sets"
    assert [t.name for t in selection.chapters[0].topics] == ["Venn diagrams"]
    assert selection.catalog_id == "ncert-cbse"
    assert selection.catalog_version == catalog.manifest().catalog_version
    assert selection.track == "ncert"


def test_custom_topics_follow_catalog_topics_with_reserved_ids():
    selection, _ = resolve.resolve_scope(
        11, scope("mathematics", [("ch-01-sets", ["venn-diagrams"], ["Power set"])])
    )
    topics = selection.chapters[0].topics
    assert [(t.id, t.name) for t in topics] == [
        ("venn-diagrams", "Venn diagrams"),
        ("custom-topic-1", "Power set"),
    ]


def test_chapters_come_back_in_catalog_order():
    selection, _ = resolve.resolve_scope(
        11,
        scope(
            "mathematics",
            [("ch-02-relations-and-functions", [], []), ("ch-01-sets", [], [])],
        ),
    )
    assert [c.id for c in selection.chapters] == [
        "ch-01-sets",
        "ch-02-relations-and-functions",
    ]


@pytest.mark.parametrize(
    "class_level,subject_id,chapter_id,topic_ids",
    [
        (11, "no-such", "ch-01-sets", []),
        (11, "mathematics", "ch-99-nope", []),
        (11, "mathematics", "ch-01-sets", ["nope"]),
        (11, "sanskrit-core", "any", []),  # unscoped: the examiner cannot speak it
        (9, "mathematics", "ch-01-sets", []),  # a class 11 chapter in class 9
    ],
)
def test_unknown_hidden_or_wrong_class_ids_are_refused(
    class_level, subject_id, chapter_id, topic_ids
):
    with pytest.raises(resolve.ScopeInvalid):
        resolve.resolve_scope(
            class_level, scope(subject_id, [(chapter_id, topic_ids, [])])
        )


def test_a_topic_outside_the_track_is_refused():
    with pytest.raises(resolve.ScopeInvalid):
        resolve.resolve_scope(
            11,
            scope("mathematics", [("ch-01-sets", ["venn-diagrams"], [])], "olympiad"),
        )


def test_several_chapters_refuse_topic_picks():
    with pytest.raises(ValidationError, match="only when one chapter"):
        scope(
            "mathematics",
            [
                ("ch-01-sets", ["venn-diagrams"], []),
                ("ch-02-relations-and-functions", [], []),
            ],
        )


@pytest.mark.parametrize(
    "custom",
    [["x" * 101], ["two\nlines"], ["Same", "same"], [f"topic {n}" for n in range(21)]],
)
def test_custom_topics_keep_todays_limits(custom):
    with pytest.raises(ValidationError):
        scope("mathematics", [("ch-01-sets", [], custom)])


def start_request(**fields):
    return VivaStartRequest(
        student_name="Student", topic="Sets", class_level="11", **fields
    )


OLD_SELECTION = dict(
    class_level=11,
    subject_id="mathematics",
    subject_name="Maths",
    chapters=[dict(id="ch-01-sets", name="SETS!!", topics=[])],
)


def test_scope_and_selection_together_are_refused():
    with pytest.raises(ValidationError, match="not both"):
        start_request(
            curriculum_scope=scope("mathematics", [("ch-01-sets", [], [])]),
            curriculum_selection=OLD_SELECTION,
        )


def test_a_scope_may_hold_several_chapters_on_a_start_request():
    request = start_request(
        curriculum_scope=scope(
            "mathematics",
            [("ch-01-sets", [], []), ("ch-02-relations-and-functions", [], [])],
        )
    )
    assert len(request.curriculum_scope.chapters) == 2


def test_old_selection_with_known_ids_takes_catalog_names():
    adopted, subject = resolve.adopt_selection(
        CurriculumSelection.model_validate(OLD_SELECTION)
    )
    assert subject is not None
    assert adopted.subject_name == "Mathematics"
    assert adopted.chapters[0].name == "Sets"
    assert adopted.catalog_version == catalog.manifest().catalog_version


def test_old_selection_topics_take_catalog_names_except_the_students_own():
    """The record carries the catalog's version, so a catalog topic ID must
    carry the catalog's name, not whatever text the request typed beside it."""
    sent = OLD_SELECTION | {
        "chapters": [
            dict(
                id="ch-01-sets",
                name="Sets",
                topics=[
                    dict(id="venn-diagrams", name="Anything the client says"),
                    dict(id="custom-topic-1", name="Power set"),
                    dict(id="t-9-9", name="From an older app"),
                ],
            )
        ]
    }
    adopted, _ = resolve.adopt_selection(CurriculumSelection.model_validate(sent))
    assert [(t.id, t.name) for t in adopted.chapters[0].topics] == [
        ("venn-diagrams", "Venn diagrams"),
        ("custom-topic-1", "Power set"),
        ("t-9-9", "From an older app"),
    ]


def test_old_selection_with_unknown_ids_is_left_exactly_as_sent():
    sent = CurriculumSelection.model_validate(
        OLD_SELECTION
        | {"chapters": [SelectedChapter(id="ch-01-old-name", name="Old name")]}
    )
    adopted, subject = resolve.adopt_selection(sent)
    assert subject is None
    assert adopted == sent


def test_a_retired_chapter_in_a_stored_selection_still_resolves(monkeypatch):
    """Set vivas outlive catalog changes: retiring one chapter must not strip
    the catalog from the rest of the selection."""
    maths = catalog.subject(11, "mathematics")
    retired = maths.model_copy(
        update={
            "books": tuple(
                book.model_copy(
                    update={
                        "chapters": tuple(
                            c.model_copy(update={"status": "retired"})
                            if c.id == "ch-01-sets"
                            else c
                            for c in book.chapters
                        )
                    }
                )
                for book in maths.books
            )
        }
    )
    monkeypatch.setattr(catalog, "subject", lambda level, subject_id: retired)
    adopted, subject = resolve.adopt_selection(
        CurriculumSelection.model_validate(OLD_SELECTION)
    )
    assert subject is not None
    assert adopted.chapters[0].name == "Sets"


def test_a_released_app_cannot_choose_a_track():
    with pytest.raises(ValidationError):
        start_request(curriculum_selection=OLD_SELECTION | {"track": "olympiad"})
