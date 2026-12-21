"""The curriculum catalog, one subject at a time.

The apps keep what they fetch on the device under the catalog version, which
arrives with the profile (GET /me), so this is called once per subject a
student opens and again only after new content is released.
"""

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict

from app.api.deps import TokenUser
from app.curriculum import catalog
from app.curriculum.models import Chapter, Subject, Track
from app.schemas.viva import CurriculumId

router = APIRouter()

ClassLevel = Annotated[int, Path(ge=5, le=12)]
# The URL does not carry the catalog version, so a cached copy must be
# revalidated: otherwise a browser would serve yesterday's chapters after a
# release. Revalidation is a 304 with no body.
_CACHE_CONTROL = "private, no-cache"


def _held(if_none_match: str | None, etag: str) -> bool:
    """Whether the caller already has this version (RFC 9110, weak comparison).

    A proxy that compresses a response marks its ETag weak (W/"..."), and the
    header may list several tags or be "*".
    """
    if if_none_match is None:
        return False
    tags = {tag.strip().removeprefix("W/") for tag in if_none_match.split(",")}
    return "*" in tags or etag in tags


class _Published(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class TopicOut(_Published):
    id: str
    name: str
    tracks: list[Track]
    difficulty: int | None


class ChapterOut(_Published):
    id: str
    name: str
    number: int
    kind: str
    author: str | None
    topics: list[TopicOut]


class BookOut(_Published):
    id: str
    name: str
    chapters: list[ChapterOut]


class SubjectOut(_Published):
    id: str
    name: str
    streams: list[str]
    books: list[BookOut]


class SubjectResponse(BaseModel):
    catalog_version: str
    class_level: int
    subject: SubjectOut


class SubjectOptionOut(_Published):
    id: str
    name: str
    streams: list[str]


class ClassResponse(BaseModel):
    catalog_version: str
    class_level: int
    subjects: list[SubjectOptionOut]


def _chapter(chapter: Chapter) -> ChapterOut:
    """Retired topics stay resolvable for old records but are never offered."""
    return ChapterOut(
        id=chapter.id,
        name=chapter.name,
        number=chapter.number,
        kind=chapter.kind,
        author=chapter.author,
        topics=[
            TopicOut.model_validate(topic)
            for topic in chapter.topics
            if topic.status == "active"
        ],
    )


def _subject(subject: Subject) -> SubjectOut:
    return SubjectOut(
        id=subject.id,
        name=subject.name,
        streams=list(subject.streams),
        books=[
            BookOut(
                id=book.id,
                name=book.name,
                chapters=[_chapter(c) for c in book.chapters if c.status == "active"],
            )
            for book in subject.books
        ],
    )


@router.get(
    "/classes/{class_level}",
    response_model=ClassResponse,
    responses={304: {"description": "The device already has this version."}},
)
async def read_class(
    class_level: ClassLevel,
    response: Response,
    user: TokenUser,
    if_none_match: Annotated[str | None, Header()] = None,
):
    """The subjects of one class. A student gets theirs with the profile; this
    is for a teacher, whose classes belong to their groups."""
    version = catalog.manifest().catalog_version
    headers = {"ETag": f'"{version}"', "Cache-Control": _CACHE_CONTROL}
    if _held(if_none_match, headers["ETag"]):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return ClassResponse(
        catalog_version=version,
        class_level=class_level,
        subjects=[
            SubjectOptionOut.model_validate(subject)
            for subject in catalog.class_index(class_level)
            if subject.status == "ready"
        ],
    )


@router.get(
    "/classes/{class_level}/subjects/{subject_id}",
    response_model=SubjectResponse,
    responses={304: {"description": "The device already has this version."}},
)
async def read_subject(
    class_level: ClassLevel,
    subject_id: Annotated[CurriculumId, Path()],
    response: Response,
    # A valid token is enough: the syllabus is not personal data, so this
    # route spends no database read on the account check.
    user: TokenUser,
    if_none_match: Annotated[str | None, Header()] = None,
):
    version = catalog.manifest().catalog_version
    headers = {"ETag": f'"{version}"', "Cache-Control": _CACHE_CONTROL}
    subject = catalog.subject(class_level, subject_id)
    if subject is None or subject.status != "ready":
        raise HTTPException(404, "Subject not found")
    if _held(if_none_match, headers["ETag"]):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return SubjectResponse(
        catalog_version=version, class_level=class_level, subject=_subject(subject)
    )
