"""The shape of the catalog files under app/curriculum/data."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

# Retired entries stay resolvable for history and set vivas; pickers hide them.
Status = Literal["active", "retired"]


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Topic(_Entry):
    id: str
    name: str
    # Stored for later; nothing reads it yet.
    difficulty: int | None = None
    # The headings under the topic in the textbook, in book order.
    subtopics: tuple[str, ...] = ()
    status: Status = "active"


class Chapter(_Entry):
    id: str
    name: str
    number: int
    status: Status = "active"
    topics: tuple[Topic, ...] = ()

    @property
    def active_topics(self) -> tuple[Topic, ...]:
        return tuple(t for t in self.topics if t.status == "active")

    def topic(self, topic_id: str) -> Topic | None:
        return next((t for t in self.topics if t.id == topic_id), None)


class Book(_Entry):
    id: str
    name: str
    chapters: tuple[Chapter, ...]


class SubjectSummary(_Entry):
    id: str
    name: str
    streams: tuple[str, ...] = ()
    # Unscoped subjects are never offered: no chapters yet, or a language the
    # examiner cannot speak.
    status: Literal["ready", "unscoped"]


class Subject(SubjectSummary):
    # True once the subject's topics are the real syllabus headings. Until
    # then they are a few loose names, too thin to narrow a viva to: a chapter
    # is assessed whole.
    topics_complete: bool = False
    books: tuple[Book, ...]

    @property
    def chapters(self) -> tuple[Chapter, ...]:
        """Every chapter in catalog order, across books."""
        return tuple(c for book in self.books for c in book.chapters)

    def chapter(self, chapter_id: str) -> Chapter | None:
        return next((c for c in self.chapters if c.id == chapter_id), None)


class Manifest(_Entry):
    catalog_id: str
    catalog_version: str
    class_levels: tuple[int, ...]
