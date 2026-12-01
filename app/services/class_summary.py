"""The class at a glance, computed from one group's members, vivas and results.

Pure arithmetic, no I/O, so every number a teacher sees is easy to check.
The picture is of the class as it is now: results of students who have left
stay in each viva's results, but not in these totals.

There is no score. Progress is counted from the reports' concept stages
(starting, building, secure, extending).
"""

import datetime
from collections import defaultdict
from collections.abc import Iterable

from app.db.assignment_repository import Assignment, AssignmentResult
from app.db.group_repository import GroupMember
from app.evaluation.contracts import STAGES, StageCounts
from app.schemas.assignment import (
    AssignmentSummary,
    ClassSummaryResponse,
    StudentSummary,
)


def total(results: Iterable[AssignmentResult]) -> StageCounts:
    """Concepts at each stage, added up across reports."""
    counts = StageCounts()
    for result in results:
        if result.feedback is None:
            continue
        for stage in STAGES:
            setattr(
                counts,
                stage,
                getattr(counts, stage) + getattr(result.feedback.progress, stage),
            )
    return counts


def summarise(
    members: list[GroupMember],
    assignments: list[Assignment],
    results: list[AssignmentResult],
    today: datetime.date,
) -> ClassSummaryResponse:
    member_ids = {m.student_id for m in members}
    assignment_ids = {a.assignment_id for a in assignments}
    current = [
        r
        for r in results
        if r.student_id in member_ids and r.assignment_id in assignment_ids
    ]

    by_student: dict[str, list[AssignmentResult]] = defaultdict(list)
    by_assignment: dict[str, list[AssignmentResult]] = defaultdict(list)
    for r in current:
        by_student[r.student_id].append(r)
        by_assignment[r.assignment_id].append(r)

    students = [
        _student(m, by_student[m.student_id], assignments, today) for m in members
    ]
    # Who needs a look first, then by name, so the list reads like a register.
    students.sort(key=lambda s: (not s.needs_attention, s.name.casefold()))

    return ClassSummaryResponse(
        member_count=len(members),
        assignment_count=len(assignments),
        completed=len(current),
        expected=len(members) * len(assignments),
        progress=total(current),
        students=students,
        assignments=[
            AssignmentSummary(
                assignment_id=a.assignment_id,
                title=a.title,
                due_on=a.due_on,
                completed=len(by_assignment[a.assignment_id]),
                progress=total(by_assignment[a.assignment_id]),
            )
            for a in assignments
        ],
    )


def _student(
    member: GroupMember,
    done: list[AssignmentResult],
    assignments: list[Assignment],
    today: datetime.date,
) -> StudentSummary:
    done_ids = {r.assignment_id for r in done}
    joined = member.joined_at.date()
    # Overdue only if it was due after they joined and the day has passed.
    overdue = sum(
        1
        for a in assignments
        if a.due_on is not None
        and joined <= a.due_on < today
        and a.assignment_id not in done_ids
    )
    latest = max(done, key=lambda r: (r.completed_at, r.assignment_id), default=None)
    # A concept still at "starting" in their latest viva: a gap that stayed.
    gap_in_latest = (
        latest is not None
        and latest.feedback is not None
        and latest.feedback.progress.starting > 0
    )
    return StudentSummary(
        student_id=member.student_id,
        name=member.name,
        completed=len(done),
        progress=total(done),
        overdue=overdue,
        needs_attention=overdue > 0 or gap_in_latest,
    )
