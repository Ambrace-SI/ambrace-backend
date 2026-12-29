"""Turn what a client asked for into a scope the catalog vouches for.

The catalog, not the client, is the authority on names: a viva's scope is
built from IDs, so the examiner is told what the syllabus says rather than
whatever text a request carried.
"""

from typing import NamedTuple

from app.curriculum import catalog
from app.curriculum.models import Chapter, Subject
from app.domain.curriculum import (
    CUSTOM_TOPIC_PREFIX,
    CurriculumSelection,
    SelectedChapter,
    SelectedTopic,
)
from app.domain.learning import ChapterRef
from app.schemas.viva import CurriculumScopeRequest


class ScopeInvalid(ValueError):
    """The requested scope is not in the catalog. The message is safe to show."""


_GONE = "That chapter is no longer available. Please choose again."


def _selection(
    class_level: int, subject: Subject, chapter: Chapter, topics: list[SelectedTopic]
) -> CurriculumSelection:
    manifest = catalog.manifest()
    return CurriculumSelection(
        catalog_id=manifest.catalog_id,
        catalog_version=manifest.catalog_version,
        class_level=class_level,
        subject_id=subject.id,
        subject_name=subject.name,
        chapters=[SelectedChapter(id=chapter.id, name=chapter.name, topics=topics)],
    )


def resolve_scope(
    class_level: int, scope: CurriculumScopeRequest
) -> tuple[CurriculumSelection, Subject]:
    """Name every requested ID from the catalog, or refuse the whole scope."""
    subject = catalog.ready_subject(class_level, scope.subject_id)
    if subject is None:
        raise ScopeInvalid("That subject is not available.")
    chapter = subject.chapter(scope.chapter_id)
    if chapter is None or chapter.status != "active":
        raise ScopeInvalid(_GONE)
    active = {topic.id: topic.name for topic in chapter.active_topics}
    if not active.keys() >= set(scope.topic_ids):
        raise ScopeInvalid(_GONE)
    topics = [
        SelectedTopic(id=topic_id, name=active[topic_id])
        for topic_id in scope.topic_ids
    ] + [
        SelectedTopic(id=f"{CUSTOM_TOPIC_PREFIX}{number}", name=name)
        for number, name in enumerate(scope.custom_topics, start=1)
    ]
    return _selection(class_level, subject, chapter, topics), subject


def adopt_selection(
    selection: CurriculumSelection,
) -> tuple[CurriculumSelection, Subject | None]:
    """Give a client-named selection the catalog's names when its IDs resolve.

    Released apps send names from their own bundled catalog, which may be
    older than this one, and set vivas are stored with their names. A
    selection the catalog does not recognise is used exactly as sent, as it
    always was. Within a chapter the catalog knows, a topic ID it knows takes
    its name too; the student's own topics and IDs from an older catalog keep
    the text sent. A retired chapter still resolves: set vivas outlive catalog
    changes.
    """
    subject = catalog.ready_subject(selection.class_level, selection.subject_id)
    chosen = selection.chapters[0]
    chapter = subject.chapter(chosen.id) if subject else None
    if subject is None or chapter is None:
        return selection, None
    topics = [
        SelectedTopic(
            id=topic.id,
            name=known.name if (known := chapter.topic(topic.id)) else topic.name,
        )
        for topic in chosen.topics
    ]
    return _selection(selection.class_level, subject, chapter, topics), subject


class KnownChapter(NamedTuple):
    """A chapter the catalog vouches for, with the catalog's own names."""

    ref: ChapterRef
    subject_name: str
    chapter_name: str


def known_chapter(selection: CurriculumSelection | None) -> KnownChapter | None:
    """The selection's chapter, or None when the catalog does not know it."""
    ref = stored_chapter(selection)
    if ref is None:
        return None
    subject = catalog.ready_subject(ref.class_level, ref.subject_id)
    chapter = subject.chapter(ref.chapter_id) if subject else None
    if subject is None or chapter is None:
        return None
    return KnownChapter(ref, subject.name, chapter.name)


def stored_chapter(selection: CurriculumSelection | None) -> ChapterRef | None:
    """The selection's chapter exactly as stored, with no catalog check.

    For forgetting only: a chapter that has since left the catalog must still
    be erasable.
    """
    if selection is None or not selection.chapters:
        return None
    return ChapterRef(
        subject_id=selection.subject_id,
        class_level=selection.class_level,
        chapter_id=selection.chapters[0].id,
    )
