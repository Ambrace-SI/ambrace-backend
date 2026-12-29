import hashlib
import json
import re
from pathlib import Path

from app.curriculum import catalog

DATA_DIR = Path(catalog.__file__).parent / "data"
ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def test_manifest_lists_classes_and_a_version():
    manifest = catalog.manifest()
    assert manifest.class_levels == (5, 6, 7, 8, 9, 10, 11, 12)
    assert manifest.catalog_version.startswith("sha256-")


def test_the_version_is_the_hash_of_the_data_that_ships():
    """Devices keep a subject until the version changes, so a data file edited
    without rebuilding (scripts/build_curriculum.py) would never reach them."""
    digest = hashlib.sha256()
    for folder in sorted(DATA_DIR.glob("class-*")):
        index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
        for entry in index["subjects"]:
            path = folder / f"{entry['id']}.json"
            subject = json.loads(path.read_text(encoding="utf-8"))
            digest.update(
                json.dumps(subject, sort_keys=True, ensure_ascii=True).encode()
            )
    assert catalog.manifest().catalog_version == f"sha256-{digest.hexdigest()}"


def test_subject_keeps_existing_ids():
    maths = catalog.subject(11, "mathematics")
    assert maths is not None
    sets = maths.chapter("ch-01-sets")
    assert sets is not None
    assert sets.topics[0].id == "types-of-sets"


def test_unknown_class_or_subject_is_none_not_an_error():
    assert catalog.subject(11, "no-such-subject") is None
    assert catalog.subject(4, "mathematics") is None
    # index.json sits beside the subject files; it is not a subject.
    assert catalog.subject(9, "index") is None
    assert catalog.class_index(4) == ()


def test_unspeakable_and_empty_subjects_are_unscoped():
    index = {s.id: s.status for s in catalog.class_index(9)}
    assert index["sanskrit"] == "unscoped"
    assert index["interdisciplinary-area"] == "unscoped"
    assert index["science"] == "ready"


def test_every_file_is_valid_and_ids_are_unique_and_never_lost():
    resolvable = set()
    for level in catalog.manifest().class_levels:
        for summary in catalog.class_index(level):
            subject = catalog.subject(level, summary.id)
            assert subject is not None
            base = f"{level:02d}/{subject.id}"
            resolvable.add(base)
            chapters = [c for book in subject.books for c in book.chapters]
            assert len({c.id for c in chapters}) == len(chapters), base
            for chapter in chapters:
                resolvable.add(f"{base}/{chapter.id}")
                assert len(chapter.topics) <= 100
                assert len({t.id for t in chapter.topics}) == len(chapter.topics)
                for entry in (subject, chapter, *chapter.topics):
                    assert ID_PATTERN.fullmatch(entry.id) and len(entry.id) <= 160
                    assert 1 <= len(entry.name) <= 300
                resolvable.update(f"{base}/{chapter.id}/{t.id}" for t in chapter.topics)
    locked = set((DATA_DIR / "ids.lock").read_text(encoding="utf-8").split())
    assert locked and locked <= resolvable


def test_a_researched_subject_carries_its_real_syllabus_topics():
    science = catalog.subject(9, "science")
    assert science is not None and science.topics_complete
    cell = science.chapter("ch-02-cell-the-building-block-of-life")
    assert cell is not None
    active = [t for t in cell.topics if t.status == "active"]
    assert "How to Study Cells?" in [t.name for t in active]
    assert all(t.subtopics for t in active)
    # The loose topics it replaced stay resolvable for history, hidden from pickers.
    old = cell.topic("cell-membrane")
    assert old is not None and old.status == "retired"


def test_a_researched_subject_has_no_loose_topics_left():
    """A chapter the research skipped is assessed whole, not by three loose names."""
    maths = catalog.subject(9, "mathematics")
    assert maths is not None and maths.topics_complete
    lines = maths.chapter("ch-10-lines-and-angles")
    assert lines is not None
    assert not [t for t in lines.topics if t.status == "active"]


def test_topics_outside_the_cbse_syllabus_are_not_imported():
    physics = catalog.subject(11, "physics")
    assert physics is not None and physics.topics_complete
    economics = catalog.subject(11, "economics")
    assert economics is not None
    names = [c.name for c in economics.chapters]
    # CBSE assesses Indian Economic Development in class 12.
    assert not any("Eve of Independence" in name for name in names)


def test_a_subject_without_research_is_not_complete():
    science = catalog.subject(8, "science")
    assert science is not None and not science.topics_complete


def test_every_class_12_chapter_a_student_can_pick_has_topics():
    for summary in catalog.class_index(12):
        subject = catalog.subject(12, summary.id)
        assert subject is not None and subject.topics_complete, summary.id
        if summary.status != "ready":
            continue
        for chapter in subject.chapters:
            if chapter.status == "retired":
                continue
            names = [t.name for t in chapter.topics if t.status == "active"]
            assert names, f"{summary.id}: {chapter.name}"
            assert len(set(names)) == len(names), f"{summary.id}: {chapter.name}"


def test_class_12_topics_carry_the_ncert_section_number():
    physics = catalog.subject(12, "physics")
    assert physics is not None
    capacitance = physics.chapter("ch-02-electrostatic-potential-and-capacitance")
    assert capacitance is not None
    topic = capacitance.topic("t-2-14")
    assert topic is not None and topic.name == "Combination of Capacitors"
    assert topic.subtopics


def test_chapters_cbse_dropped_from_class_12_are_retired_not_deleted():
    computing = catalog.subject(12, "computer-science")
    assert computing is not None
    status = {c.name: c.status for c in computing.chapters}
    assert status["Queue"] == status["Sorting"] == "retired"
    assert status["Stack"] == status["Functions"] == "active"


def test_senior_subjects_carry_their_streams():
    streams = {s.id: s.streams for s in catalog.class_index(11)}
    assert streams["physics"] == ("science",)
    assert streams["accountancy"] == ("commerce",)
    assert streams["economics"] == ("science", "commerce", "humanities")
    assert streams["english-core"] == ("science", "commerce", "humanities")
    assert {s.id: s.streams for s in catalog.class_index(12)}["history"] == (
        "humanities",
    )
    assert all(not s.streams for s in catalog.class_index(9))


def test_language_sections_outside_the_textbooks_are_chapters_of_their_own():
    english = catalog.subject(10, "english-language-and-literature")
    assert english is not None
    books = {book.id: book for book in english.books}
    assert [c.name for c in books["grammar"].chapters] == [
        "Determiners",
        "Tenses",
        "Modals",
        "Subject-Verb Concord",
        "Reported Speech",
    ]
    assert {"reading", "writing"} <= set(books)
    tenses = english.chapter("grammar-02-tenses")
    assert tenses is not None and len(tenses.topics) == 4
    numbers = [c.number for c in english.chapters]
    assert numbers == sorted(set(numbers))


def test_a_section_without_researched_topics_is_a_whole_chapter():
    hindi = catalog.subject(10, "hindi-course-a")
    assert hindi is not None
    letter = hindi.chapter("rachnatmak-lekhan-02-patra-lekhan")
    assert letter is not None and letter.topics == ()
    assert hindi.chapter("vyakaran-02-vachya").name == "वाच्य"
