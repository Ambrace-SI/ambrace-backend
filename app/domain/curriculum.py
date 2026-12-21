"""Stored curriculum snapshots, independent of HTTP validation and active catalogs.

Names record what the session used. Missing provenance stays unknown on older
records; it must not be silently attributed to today's catalog revision.
"""

from pydantic import BaseModel, Field


class SelectedTopic(BaseModel):
    """The ID and name used for a catalog topic or a student-defined focus."""

    id: str
    name: str


class SelectedChapter(BaseModel):
    """Stored chapter snapshot; no topics means entire-chapter coverage."""

    id: str
    name: str
    topics: list[SelectedTopic] = Field(default_factory=list)


class CurriculumSelection(BaseModel):
    """Client-supplied session scope, preserved independently of catalog changes."""

    catalog_id: str | None = None
    catalog_version: str | None = None
    # Which syllabus the topics were drawn from; None on records saved before
    # tracks existed, which were all NCERT.
    track: str | None = None
    class_level: int
    subject_id: str
    subject_name: str
    chapters: list[SelectedChapter]


def scope_label(selection: CurriculumSelection) -> str:
    """How a scope is named in lists: its chapter, or how many chapters it spans."""
    if len(selection.chapters) == 1:
        return selection.chapters[0].name
    return f"{selection.subject_name}: {len(selection.chapters)} chapters"


def viva_title(selection: CurriculumSelection) -> str:
    """A viva's history title; one chapter also names the topics it focused on."""
    label = scope_label(selection)
    if len(selection.chapters) == 1 and selection.chapters[0].topics:
        return f"{label}: {', '.join(t.name for t in selection.chapters[0].topics)}"
    return label
