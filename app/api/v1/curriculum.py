"""The curriculum catalog: a class's subjects, and one subject's chapters.

A subject's address carries the catalog version, which arrives with the
profile (GET /me) or the class list. The same address therefore always gives
the same answer, so a browser keeps it without asking again, and a content
release is simply a new address.
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Response
from pydantic import BaseModel

from app.api.deps import TokenUser
from app.curriculum import catalog
from app.schemas.profile import SubjectOption
from app.schemas.viva import CurriculumId

router = APIRouter()

ClassLevel = Annotated[int, Path(ge=5, le=12)]
_KEEP_FOREVER = "private, max-age=31536000, immutable"


class TopicOut(BaseModel):
    id: str
    name: str


class ChapterOut(BaseModel):
    id: str
    name: str
    topics: list[TopicOut]


class ClassResponse(BaseModel):
    catalog_version: str
    class_level: int
    subjects: list[SubjectOption]


class SubjectResponse(BaseModel):
    """One subject's chapters in catalog order. Retired entries are left out."""

    id: str
    name: str
    chapters: list[ChapterOut]


@router.get("/classes/{class_level}", response_model=ClassResponse)
async def read_class(class_level: ClassLevel, user: TokenUser):
    """The subjects of one class. A student gets theirs with the profile; this
    is for a teacher, whose classes belong to their groups."""
    return ClassResponse(
        catalog_version=catalog.manifest().catalog_version,
        class_level=class_level,
        subjects=[
            SubjectOption.model_validate(subject)
            for subject in catalog.ready_subjects(class_level)
        ],
    )


@router.get(
    "/{version}/classes/{class_level}/subjects/{subject_id}",
    response_model=SubjectResponse,
)
async def read_subject(
    version: Annotated[CurriculumId, Path()],
    class_level: ClassLevel,
    subject_id: Annotated[CurriculumId, Path()],
    response: Response,
    # A valid token is enough: the syllabus is not personal data, so this
    # route spends no database read on the account check.
    user: TokenUser,
):
    subject = catalog.ready_subject(class_level, subject_id)
    if subject is None or version != catalog.manifest().catalog_version:
        raise HTTPException(404, "Subject not found")
    response.headers["Cache-Control"] = _KEEP_FOREVER
    return SubjectResponse(
        id=subject.id,
        name=subject.name,
        chapters=[
            ChapterOut(
                id=chapter.id,
                name=chapter.name,
                topics=[
                    TopicOut(id=topic.id, name=topic.name)
                    for topic in chapter.active_topics
                ],
            )
            for chapter in subject.chapters
            if chapter.status == "active"
        ],
    )
