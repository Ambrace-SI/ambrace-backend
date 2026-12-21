"""Turn what a client asked for into a scope the catalog vouches for.

The catalog, not the client, is the authority on names: a viva's scope is
built from IDs, so the examiner is told what the syllabus says rather than
whatever text a request carried.
"""

from collections.abc import Sequence
from typing import Protocol

from app.curriculum import catalog
from app.curriculum.models import Subject, Track
from app.domain.curriculum import CurriculumSelection, SelectedChapter, SelectedTopic

CUSTOM_TOPIC_PREFIX = "custom-topic-"


class ScopeInvalid(ValueError):
    """The requested scope is not in the catalog. The message is safe to show."""


class _ScopeChapter(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def topic_ids(self) -> Sequence[str]: ...
    @property
    def custom_topics(self) -> Sequence[str]: ...


class CurriculumScope(Protocol):
    @property
    def subject_id(self) -> str: ...
    @property
    def track(self) -> Track: ...
    @property
    def chapters(self) -> Sequence[_ScopeChapter]: ...


_GONE = "That chapter is no longer available. Please choose again."


def _ready_subject(class_level: int, subject_id: str) -> Subject | None:
    subject = catalog.subject(class_level, subject_id)
    return subject if subject and subject.status == "ready" else None


def resolve_scope(
    class_level: int, scope: CurriculumScope
) -> tuple[CurriculumSelection, Subject]:
    """Name every requested ID from the catalog, or refuse the whole scope."""
    subject = _ready_subject(class_level, scope.subject_id)
    if subject is None:
        raise ScopeInvalid("That subject is not available.")
    requested = {chapter.id: chapter for chapter in scope.chapters}
    chapters = []
    # Catalog order, whatever order the client listed them in.
    for source in subject.chapters:
        chosen = requested.pop(source.id, None)
        if chosen is None:
            continue
        if source.status != "active":
            raise ScopeInvalid(_GONE)
        topics = []
        for topic_id in chosen.topic_ids:
            topic = source.topic(topic_id)
            if (
                topic is None
                or topic.status != "active"
                or scope.track not in topic.tracks
            ):
                raise ScopeInvalid(_GONE)
            topics.append(SelectedTopic(id=topic.id, name=topic.name))
        topics.extend(
            SelectedTopic(id=f"{CUSTOM_TOPIC_PREFIX}{number}", name=name)
            for number, name in enumerate(chosen.custom_topics, start=1)
        )
        chapters.append(SelectedChapter(id=source.id, name=source.name, topics=topics))
    if requested:
        raise ScopeInvalid(_GONE)
    manifest = catalog.manifest()
    return (
        CurriculumSelection(
            catalog_id=manifest.catalog_id,
            catalog_version=manifest.catalog_version,
            track=scope.track,
            class_level=class_level,
            subject_id=subject.id,
            subject_name=subject.name,
            chapters=chapters,
        ),
        subject,
    )


def adopt_selection(
    selection: CurriculumSelection,
) -> tuple[CurriculumSelection, Subject | None]:
    """Give a client-named selection the catalog's names when its IDs resolve.

    Released apps send names from their own bundled catalog, which may be
    older than this one. A selection the catalog does not recognise is used
    exactly as sent, as it always was, so those apps keep working. Within a
    chapter the catalog knows, a topic ID it knows takes its name too; the
    student's own topics and IDs from an older catalog keep the text sent.
    """
    subject = _ready_subject(selection.class_level, selection.subject_id)
    if subject is None:
        return selection, None
    sources = [subject.chapter(chapter.id) for chapter in selection.chapters]
    # A retired chapter still resolves: set vivas outlive catalog changes.
    if any(source is None for source in sources):
        return selection, None
    manifest = catalog.manifest()
    # A fresh record, not a copy of the request: what is stored and planned is
    # the server's scope, with fields (a track) a client request cannot carry.
    return (
        CurriculumSelection(
            catalog_id=manifest.catalog_id,
            catalog_version=manifest.catalog_version,
            track=selection.track,
            class_level=selection.class_level,
            subject_id=subject.id,
            subject_name=subject.name,
            chapters=[
                SelectedChapter(
                    id=source.id,
                    name=source.name,
                    topics=[
                        SelectedTopic(
                            id=topic.id,
                            name=known.name
                            if (known := source.topic(topic.id))
                            else topic.name,
                        )
                        for topic in chapter.topics
                    ],
                )
                for source, chapter in zip(sources, selection.chapters, strict=True)
                if source is not None
            ],
        ),
        subject,
    )
