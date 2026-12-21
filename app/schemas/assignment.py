"""Request and response shapes for vivas set for a group."""

import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from app.db.profile_repository import EducatorType
from app.domain.curriculum import CurriculumSelection
from app.evaluation.contracts import StageCounts, VivaReport
from app.schemas.viva import CurriculumScopeRequest, CurriculumSelectionRequest


class AssignmentCreateRequest(BaseModel):
    """What the group is examined on, exactly as a student would pick it.

    curriculum_scope (catalog IDs, one or more chapters) is the current shape.
    curriculum_selection (one chapter, named by the client) stays for apps
    released before it.
    """

    model_config = ConfigDict(extra="forbid")

    curriculum_scope: CurriculumScopeRequest | None = None
    curriculum_selection: CurriculumSelectionRequest | None = None
    due_on: datetime.date | None = None

    @model_validator(mode="after")
    def one_scope(self):
        if (self.curriculum_scope is None) == (self.curriculum_selection is None):
            raise ValueError("Send curriculum_scope or curriculum_selection")
        if self.curriculum_selection and len(self.curriculum_selection.chapters) != 1:
            raise ValueError("Select exactly one chapter for a viva")
        return self


class AssignmentResponse(BaseModel):
    """A set viva as its owner sees it, with how many have finished it."""

    assignment_id: str
    title: str
    curriculum_selection: CurriculumSelection
    due_on: datetime.date | None
    created_at: datetime.datetime
    completed_count: int


class StudentAssignmentResponse(BaseModel):
    """A set viva as a student sees it: who set it, and whether they have done it."""

    assignment_id: str
    group_id: str
    group_name: str
    owner_name: str
    owner_type: EducatorType
    title: str
    subject_name: str
    # What the viva covers, for the live screen and the student's report.
    curriculum_selection: CurriculumSelection
    due_on: datetime.date | None
    created_at: datetime.datetime
    status: Literal["pending", "done"]
    # Present once done: the session whose report they can open.
    session_id: str | None = None


# ------------------------------------------------------- what the owner reads


class StudentResultRow(BaseModel):
    """One student against one set viva. Students who left but finished stay."""

    student_id: str
    name: str
    status: Literal["done", "not_started"]
    in_group: bool
    # Concepts at each stage in their feedback, once they have done it.
    progress: StageCounts | None = None
    completed_at: datetime.datetime | None = None


class AssignmentResultsResponse(BaseModel):
    assignment: AssignmentResponse
    students: list[StudentResultRow]


class StudentReportResponse(BaseModel):
    """A student's report as the owner reads it. There is never a transcript."""

    student_id: str
    student_name: str
    in_group: bool
    assignment_id: str
    title: str
    curriculum_selection: CurriculumSelection
    # None when the stored feedback cannot be read (written before AMBRACE-91).
    feedback: VivaReport | None
    completed_at: datetime.datetime


class StudentSummary(BaseModel):
    student_id: str
    name: str
    completed: int
    # Concepts at each stage across their reports.
    progress: StageCounts
    # Vivas past their due day that the student has not done.
    overdue: int
    needs_attention: bool


class AssignmentSummary(BaseModel):
    assignment_id: str
    title: str
    due_on: datetime.date | None
    completed: int
    progress: StageCounts


class ClassSummaryResponse(BaseModel):
    """The class at a glance: computed, not written by a model."""

    member_count: int
    assignment_count: int
    # Finished vivas by current members, out of members x vivas set.
    completed: int
    expected: int
    # Concepts at each stage across every report: where the class is, not a mark.
    progress: StageCounts
    students: list[StudentSummary]
    assignments: list[AssignmentSummary]
