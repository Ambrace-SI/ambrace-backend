"""Vivas a teacher or parent sets for a group, and how students take them.

- Only the group's owner can set, list or remove its vivas.
- Only a student in the group can see and start them. The viva is built on
  the server from the assignment, so a student cannot change its scope.
- The first finished viva per student is passed back to the owner (report
  only, never the transcript); later attempts are the student's practice.
"""

import datetime
from collections import defaultdict

from app.curriculum.resolve import ScopeInvalid, resolve_scope
from app.db.assignment_repository import (
    Assignment,
    AssignmentRepository,
    AssignmentResult,
)
from app.db.group_repository import Group, GroupNotFound, GroupRepository
from app.db.models import AssignmentRef, VivaSession, new_session_id, utc_now
from app.db.profile_repository import ProfileRepository, is_educator
from app.domain.curriculum import CurriculumSelection
from app.domain.viva_language import DEFAULT_VIVA_LANGUAGE, VivaLanguage
from app.schemas.assignment import (
    AssignmentCreateRequest,
    AssignmentResponse,
    AssignmentResultsResponse,
    ClassSummaryResponse,
    StudentAssignmentResponse,
    StudentReportResponse,
    StudentResultRow,
)
from app.schemas.viva import CurriculumSelectionRequest, VivaStartRequest
from app.services.class_summary import summarise
from app.services.group_service import AccountTypeRequired
from app.services.viva_service import VivaService

MAX_ASSIGNMENTS_PER_GROUP = 100


class ResultNotFound(Exception):
    """The student has not finished this viva (or it was removed)."""


def _result_row(
    student_id: str, name: str, in_group: bool, result: AssignmentResult | None
) -> StudentResultRow:
    return StudentResultRow(
        student_id=student_id,
        name=name,
        in_group=in_group,
        status="done" if result else "not_started",
        progress=result.feedback.progress if result and result.feedback else None,
        completed_at=result.completed_at if result else None,
    )


class AssignmentInvalid(ValueError):
    """The request is well formed but does not fit this group; the message says why."""


class AssignmentResultRecorder:
    """Hands a finished viva's report to the assignment it was started from."""

    def __init__(self, assignments: AssignmentRepository):
        self.assignments = assignments

    async def record(self, session: VivaSession) -> None:
        if session.assignment is None or session.feedback is None:
            return
        await self.assignments.record_result(
            session.assignment.group_id,
            AssignmentResult(
                assignment_id=session.assignment.assignment_id,
                student_id=session.user_id,
                student_name=session.student_name,
                session_id=session.id,
                # Educators never see where the student was before this viva. A
                # key goes too: it can reveal an earlier viva and its language.
                feedback=session.feedback.model_copy(
                    update={
                        "previous_stages": None,
                        "concepts": [
                            finding.model_copy(update={"concept_key": None})
                            for finding in session.feedback.concepts
                        ],
                    }
                ),
                completed_at=session.ended_at or utc_now(),
            ),
        )


class AssignmentService:
    def __init__(
        self,
        groups: GroupRepository,
        assignments: AssignmentRepository,
        profiles: ProfileRepository,
        viva: VivaService,
    ):
        self.groups = groups
        self.assignments = assignments
        self.profiles = profiles
        self.viva = viva

    async def _owned_group(self, user_id: str, group_id: str) -> Group:
        group = await self.groups.get_group(group_id)
        if group is None or group.owner_id != user_id:
            raise GroupNotFound
        return group

    # ---------------------------------------------------------------- owner

    async def create(
        self, user_id: str, group_id: str, request: AssignmentCreateRequest
    ) -> AssignmentResponse:
        group = await self._owned_group(user_id, group_id)
        selection = self._selection(group, request)
        if request.due_on is not None and request.due_on < utc_now().date():
            raise AssignmentInvalid("The due date has already passed.")
        existing = await self.assignments.list_assignments(group_id)
        if len(existing) >= MAX_ASSIGNMENTS_PER_GROUP:
            raise AssignmentInvalid("This group has reached the limit of vivas.")
        now = utc_now()
        assignment = Assignment(
            assignment_id=new_session_id(now),
            group_id=group_id,
            title=selection.chapters[0].name,
            curriculum_selection=selection,
            due_on=request.due_on,
            created_at=now,
        )
        await self.assignments.create_assignment(assignment)
        return self._owner_view(assignment, 0)

    @staticmethod
    def _selection(
        group: Group, request: AssignmentCreateRequest
    ) -> CurriculumSelection:
        """The scope to store, named by the catalog when IDs are sent.

        A set viva keeps the chapter as chosen. A whole chapter's topics are
        drawn when each student starts, so no two need be alike.
        """
        if request.curriculum_scope is not None:
            if group.class_level is None:
                raise AssignmentInvalid(
                    "Set the group's class before choosing chapters."
                )
            try:
                return resolve_scope(group.class_level, request.curriculum_scope)[0]
            except ScopeInvalid as invalid:
                raise AssignmentInvalid(str(invalid)) from None
        selection = request.curriculum_selection
        assert selection is not None  # the request requires one of the two
        if group.class_level is not None and selection.class_level != group.class_level:
            raise AssignmentInvalid(
                f"This group is for Class {group.class_level}. "
                f"Pick a Class {group.class_level} chapter."
            )
        return selection

    @staticmethod
    def _owner_view(assignment: Assignment, completed: int) -> AssignmentResponse:
        """`completed` counts current members, not those who left after finishing."""
        return AssignmentResponse(
            assignment_id=assignment.assignment_id,
            title=assignment.title,
            curriculum_selection=assignment.curriculum_selection,
            due_on=assignment.due_on,
            created_at=assignment.created_at,
            completed_count=completed,
        )

    async def list_for_group(
        self, user_id: str, group_id: str
    ) -> list[AssignmentResponse]:
        await self._owned_group(user_id, group_id)
        assignments = await self.assignments.list_assignments(group_id)
        members = {m.student_id for m in await self.groups.list_members(group_id)}
        completed: dict[str, int] = defaultdict(int)
        for result in await self.assignments.list_group_results(group_id):
            if result.student_id in members:
                completed[result.assignment_id] += 1
        return [self._owner_view(a, completed[a.assignment_id]) for a in assignments]

    async def results(
        self, user_id: str, group_id: str, assignment_id: str
    ) -> AssignmentResultsResponse:
        """Everyone in the group against one viva, and anyone who left after finishing it."""
        await self._owned_group(user_id, group_id)
        assignment = await self.assignments.get_assignment(group_id, assignment_id)
        members = await self.groups.list_members(group_id)
        results = {
            r.student_id: r
            for r in await self.assignments.list_results(group_id, assignment_id)
        }
        rows = [
            _result_row(m.student_id, m.name, True, results.get(m.student_id))
            for m in members
        ]
        in_group = {m.student_id for m in members}
        rows += [
            _result_row(r.student_id, r.student_name or "Former student", False, r)
            for r in results.values()
            if r.student_id not in in_group
        ]
        rows.sort(key=lambda row: row.name.casefold())
        return AssignmentResultsResponse(
            assignment=self._owner_view(
                assignment, sum(1 for r in results if r in in_group)
            ),
            students=rows,
        )

    async def report(
        self, user_id: str, group_id: str, assignment_id: str, student_id: str
    ) -> StudentReportResponse:
        """A student's report for the owner: the feedback, never the transcript."""
        await self._owned_group(user_id, group_id)
        assignment = await self.assignments.get_assignment(group_id, assignment_id)
        result = await self.assignments.get_result(group_id, assignment_id, student_id)
        if result is None:
            raise ResultNotFound
        members = await self.groups.list_members(group_id)
        member = next((m for m in members if m.student_id == student_id), None)
        return StudentReportResponse(
            student_id=student_id,
            student_name=(member.name if member else None)
            or result.student_name
            or "Former student",
            in_group=member is not None,
            assignment_id=assignment_id,
            title=assignment.title,
            curriculum_selection=assignment.curriculum_selection,
            feedback=result.feedback,
            completed_at=result.completed_at,
        )

    async def summary(self, user_id: str, group_id: str) -> ClassSummaryResponse:
        await self._owned_group(user_id, group_id)
        return summarise(
            await self.groups.list_members(group_id),
            await self.assignments.list_assignments(group_id),
            await self.assignments.list_group_results(group_id),
            utc_now().date(),
        )

    async def delete(self, user_id: str, group_id: str, assignment_id: str) -> None:
        await self._owned_group(user_id, group_id)
        await self.assignments.get_assignment(group_id, assignment_id)
        await self.assignments.delete_assignment(group_id, assignment_id)

    # -------------------------------------------------------------- student

    async def list_for_student(self, user_id: str) -> list[StudentAssignmentResponse]:
        """Every viva set in the student's groups: not done first, soonest due first."""
        memberships = await self.groups.list_memberships(user_id)
        if not memberships:
            return []
        groups = {
            g.group_id: g
            for g in await self.groups.get_groups([m.group_id for m in memberships])
        }
        done = {
            (c.group_id, c.assignment_id): c
            for c in await self.assignments.list_completions(user_id)
        }
        views: list[StudentAssignmentResponse] = []
        for group_id, group in groups.items():
            for assignment in await self.assignments.list_assignments(group_id):
                completion = done.get((group_id, assignment.assignment_id))
                views.append(
                    StudentAssignmentResponse(
                        assignment_id=assignment.assignment_id,
                        group_id=group_id,
                        group_name=group.name,
                        owner_name=group.owner_name,
                        owner_type=group.owner_type,
                        title=assignment.title,
                        subject_name=assignment.curriculum_selection.subject_name,
                        curriculum_selection=assignment.curriculum_selection,
                        due_on=assignment.due_on,
                        created_at=assignment.created_at,
                        status="done" if completion else "pending",
                        session_id=completion.session_id if completion else None,
                    )
                )
        # Newest first, then (the sort is stable) not-done before done and the
        # soonest due date first; a viva with no due date comes after dated ones.
        views.sort(key=lambda view: view.assignment_id, reverse=True)
        views.sort(
            key=lambda view: (view.status == "done", view.due_on or datetime.date.max)
        )
        return views

    async def start(
        self,
        user_id: str,
        group_id: str,
        assignment_id: str,
        language: VivaLanguage = DEFAULT_VIVA_LANGUAGE,
    ) -> dict:
        """Start the set viva for this student, scoped exactly as it was set."""
        student = await self.profiles.get(user_id)
        if student is None or is_educator(student.account_type):
            raise AccountTypeRequired("student")
        if not await self.groups.is_member(user_id, group_id):
            raise GroupNotFound
        assignment = await self.assignments.get_assignment(group_id, assignment_id)
        selection = CurriculumSelectionRequest.model_validate(
            assignment.curriculum_selection.model_dump()
        )
        request = VivaStartRequest(
            student_name=student.name,
            # Replaced by the chapter and topics when the request is validated.
            topic=assignment.title,
            class_level=str(selection.class_level),
            curriculum_selection=selection,
            language=language,
        )
        return await self.viva.start_new_viva_session(
            request,
            user_id,
            AssignmentRef(group_id=group_id, assignment_id=assignment_id),
        )
