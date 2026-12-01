"""The class summary is plain arithmetic over what one group query returns."""

import datetime

from app.db.assignment_repository import Assignment, AssignmentResult
from app.db.group_repository import GroupMember
from app.domain.curriculum import CurriculumSelection
from app.evaluation.contracts import ConceptFinding, StageCounts, VivaReport
from app.services.class_summary import summarise

TODAY = datetime.date(2026, 11, 24)
JOINED = datetime.datetime(2026, 11, 1, tzinfo=datetime.UTC)


def member(student_id, name, joined=JOINED):
    return GroupMember(
        student_id=student_id, name=name, class_level=9, joined_at=joined
    )


def viva(assignment_id, title, due_on=None):
    return Assignment(
        assignment_id=assignment_id,
        group_id="g",
        title=title,
        curriculum_selection=CurriculumSelection.model_validate(
            {
                "catalog_id": "ncert-cbse",
                "class_level": 9,
                "subject_id": "science",
                "subject_name": "Science",
                "chapters": [{"id": "motion", "name": title, "topics": []}],
            }
        ),
        due_on=due_on,
        created_at=JOINED,
    )


def report(starting=0, building=0, secure=0, extending=0) -> VivaReport:
    """A report with this many concepts at each stage."""
    stages = (
        ["starting"] * starting
        + ["building"] * building
        + ["secure"] * secure
        + ["extending"] * extending
    )
    concepts = [
        ConceptFinding(
            concept=f"Concept {i}",
            stage=stage,
            support="independent",
            evidence="-",
            turn_refs=["T2"],
        )
        for i, stage in enumerate(stages, 1)
    ]
    return VivaReport(
        overview="-",
        next_goal="-",
        concepts=concepts,
        strengths=[],
        areas_to_work_on=[],
        next_steps=[],
        coverage_note="-",
        evidence_status="assessed",
        progress=StageCounts.of(concepts),
        generator_id="fake",
    )


def result(assignment_id, student_id, stages=None, name=None, day=20):
    """A result holding a report with these stage counts (default: one secure)."""
    return AssignmentResult(
        assignment_id=assignment_id,
        student_id=student_id,
        student_name=name,
        session_id=f"s-{assignment_id}-{student_id}",
        feedback=report(**(stages or {"secure": 1})),
        completed_at=datetime.datetime(2026, 11, day, tzinfo=datetime.UTC),
    )


RIYA = member("riya", "Riya Verma")
AMAN = member("aman", "Aman Gupta")
ZOYA = member("zoya", "Zoya Khan")
NONE = {"starting": 0, "building": 0, "secure": 0, "extending": 0}


def test_an_empty_group_has_nothing_to_count():
    summary = summarise([], [], [], TODAY)

    assert summary.member_count == 0
    assert summary.completed == summary.expected == 0
    assert summary.progress.model_dump() == NONE
    assert summary.students == summary.assignments == []


def test_stage_totals_add_up_across_current_members_and_vivas():
    summary = summarise(
        [RIYA, AMAN, ZOYA],
        [viva("a2", "Force"), viva("a1", "Motion")],
        [
            result("a1", "riya", {"secure": 2, "extending": 1}),
            result("a1", "aman", {"starting": 1, "building": 2}),
            result("a2", "riya", {"building": 1, "secure": 1}),
            # Someone who left: their result is history, not the class picture.
            result("a1", "gone", {"starting": 5}, name="Left Student"),
        ],
        TODAY,
    )

    assert (summary.completed, summary.expected) == (3, 6)
    assert summary.progress.model_dump() == {
        "starting": 1,
        "building": 3,
        "secure": 3,
        "extending": 1,
    }
    assert [
        (a.title, a.completed, a.progress.model_dump()) for a in summary.assignments
    ] == [
        ("Force", 1, {"starting": 0, "building": 1, "secure": 1, "extending": 0}),
        ("Motion", 2, {"starting": 1, "building": 2, "secure": 2, "extending": 1}),
    ]
    riya = next(s for s in summary.students if s.name == "Riya Verma")
    assert riya.progress.model_dump() == {
        "starting": 0,
        "building": 1,
        "secure": 3,
        "extending": 1,
    }
    assert not any("score" in key for key in summary.model_dump())


def test_a_gap_that_stayed_and_overdue_vivas_need_attention_and_come_first():
    summary = summarise(
        [RIYA, AMAN, ZOYA],
        [viva("a1", "Motion", due_on=TODAY - datetime.timedelta(days=1))],
        [
            result("a1", "riya", {"secure": 2}),
            result("a1", "aman", {"starting": 1, "secure": 1}),
        ],
        TODAY,
    )

    rows = [
        (s.name, s.completed, s.overdue, s.needs_attention) for s in summary.students
    ]
    assert rows == [
        ("Aman Gupta", 1, 0, True),
        ("Zoya Khan", 0, 1, True),
        ("Riya Verma", 1, 0, False),
    ]


def test_a_viva_due_today_or_before_someone_joined_is_not_overdue():
    late_joiner = member(
        "late",
        "Late Joiner",
        joined=datetime.datetime(2026, 11, 23, tzinfo=datetime.UTC),
    )
    summary = summarise(
        [RIYA, late_joiner],
        [
            viva("a1", "Motion", due_on=TODAY),
            viva("a2", "Force", due_on=datetime.date(2026, 11, 22)),
        ],
        [result("a2", "riya")],
        TODAY,
    )

    assert {s.name: s.overdue for s in summary.students} == {
        "Late Joiner": 0,
        "Riya Verma": 0,
    }


def test_only_the_latest_viva_decides_whether_a_gap_needs_attention():
    closed = summarise(
        [RIYA],
        [viva("a2", "Force"), viva("a1", "Motion")],
        [
            result("a1", "riya", {"starting": 1}, day=10),
            result("a2", "riya", {"secure": 1}, day=20),
        ],
        TODAY,
    )
    open_ = summarise(
        [RIYA],
        [viva("a2", "Force"), viva("a1", "Motion")],
        [
            result("a1", "riya", {"secure": 1}, day=10),
            result("a2", "riya", {"starting": 1}, day=20),
        ],
        TODAY,
    )

    assert closed.students[0].needs_attention is False
    assert open_.students[0].needs_attention is True
