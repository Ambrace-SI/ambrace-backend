"""Set vivas through the HTTP API, with the real services over a moto table.

The whole loop: a teacher sets a viva, a student sees it, starts it, the
examiner concludes it, the report is written from the transcript, and the
result reaches the teacher. Only Gemini's token minting and the evaluation
model are faked.
"""

import asyncio
import datetime
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.api.deps import (
    get_assignment_service,
    get_group_service,
    get_viva_feedback_service,
    get_viva_service,
)
from app.api.v1.assignments import limiter as assignment_limiter
from app.api.v1.groups import limiter as group_limiter
from app.api.v1.viva import limiter as viva_limiter
from app.core.auth import get_current_user
from app.db.assignment_repository import AssignmentRepository
from app.db.group_repository import GroupRepository
from app.db.models import AssignmentRef
from app.db.profile_repository import ProfileRepository, UserProfile
from app.db.session_repository import SessionRepository
from app.db.transcript_repository import TranscriptRepository
from app.domain.learning import ChapterLearning, ConceptLearning, Observation
from app.evaluation.contracts import (
    ConceptFinding,
    GapPoint,
    StageCounts,
    VivaReport,
)
from app.main import app
from app.services.assignment_service import (
    AssignmentResultRecorder,
    AssignmentService,
)
from app.services.group_service import GroupService
from app.services.viva_feedback_service import VivaFeedbackService
from app.services.viva_service import VivaService
from tests.fakes import with_inline_writer

TABLE = "test-sessions"
PROFILES = {
    "teacher": UserProfile(name="Meera Sharma", account_type="teacher"),
    "other-teacher": UserProfile(name="Arun Rao", account_type="teacher"),
    "riya": UserProfile(name="Riya Verma", class_level=9),
    "aman": UserProfile(name="Aman Gupta", class_level=9),
    "outsider": UserProfile(name="Kiran", class_level=9),
}


def selection(class_level=9, chapters=None):
    return {
        "catalog_id": "ncert-cbse",
        "class_level": class_level,
        "subject_id": "science",
        "subject_name": "Science",
        "chapters": chapters
        or [
            {
                "id": "motion",
                "name": "Motion",
                "topics": [{"id": "speed", "name": "Speed and velocity"}],
            }
        ],
    }


def make_report(starting=0, building=0, secure=1, extending=0) -> VivaReport:
    """A written report with this many concepts at each stage."""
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
            evidence="Explained it in their own words.",
            turn_refs=["T2"],
        )
        for i, stage in enumerate(stages, 1)
    ]
    return VivaReport(
        overview="You explained speed clearly.",
        next_goal="Explain why velocity needs a direction.",
        concepts=concepts,
        strengths=[],
        areas_to_work_on=[GapPoint(point="Velocity has a direction", turn_refs=["T4"])],
        next_steps=[],
        coverage_note="One short viva on motion.",
        evidence_status="assessed",
        progress=StageCounts.of(concepts),
        generator_id="fake-model:prompt-test",
    )


class FakeEvaluator:
    """Writes whichever report the test chose next."""

    id = "fake-model:prompt-test"

    def __init__(self):
        self.report = make_report()

    async def evaluate(self, data):
        return self.report


def has_score(value) -> bool:
    """True if any key anywhere in a JSON body mentions a score."""
    if isinstance(value, dict):
        return any("score" in key or has_score(v) for key, v in value.items())
    if isinstance(value, list):
        return any(has_score(v) for v in value)
    return False


TOKEN = {
    "token": "ephemeral-token",
    "model_name": "gemini-live",
    "session_duration_minutes": 10,
    "voice_name": "Kore",
}


@pytest.fixture
def world():
    with mock_aws():
        client = boto3.client("dynamodb", region_name="ap-south-1")
        client.create_table(
            TableName=TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            ProvisionedThroughput={"ReadCapacityUnits": 5, "WriteCapacityUnits": 5},
        )
        profiles = ProfileRepository(client, TABLE)
        for user_id, profile in PROFILES.items():
            asyncio.run(profiles.save(user_id, profile))
        groups = GroupRepository(client, TABLE)
        assignments = AssignmentRepository(client, TABLE)
        sessions = SessionRepository(client, TABLE)
        llm = SimpleNamespace(create_ephemeral_token=AsyncMock(return_value=TOKEN))
        transcripts = TranscriptRepository(client, TABLE)
        viva = VivaService(llm, sessions, profiles, transcripts)
        evaluator = FakeEvaluator()
        # Switched on by the `remembered` fixture.
        memory = SimpleNamespace(enabled=False, chapter=AsyncMock(), record=AsyncMock())
        identity = SimpleNamespace(user_id="teacher")
        app.dependency_overrides[get_current_user] = lambda: identity
        app.dependency_overrides[get_group_service] = lambda: GroupService(
            groups, profiles
        )
        app.dependency_overrides[get_viva_service] = lambda: viva
        # The report is written inside the first call; the second reads it.
        app.dependency_overrides[get_viva_feedback_service] = lambda: (
            with_inline_writer(
                lambda starter: VivaFeedbackService(
                    sessions,
                    transcripts,
                    evaluator,
                    AssignmentResultRecorder(assignments),
                    memory,
                    starter=starter,
                )
            )
        )
        app.dependency_overrides[get_assignment_service] = lambda: AssignmentService(
            groups, assignments, profiles, viva
        )
        for limiter in (assignment_limiter, group_limiter, viva_limiter):
            limiter.reset()

        def as_user(user_id):
            identity.user_id = user_id
            return TestClient(app)

        yield SimpleNamespace(
            api=as_user,
            llm=llm,
            sessions=sessions,
            assignments=assignments,
            evaluator=evaluator,
            memory=memory,
        )
        app.dependency_overrides.clear()


@pytest.fixture
def group(world):
    """A Class 9 group owned by the teacher, with Riya and Aman in it."""
    created = (
        world.api("teacher")
        .post("/api/v1/groups", json={"name": "9-A", "class_level": 9})
        .json()
    )
    for student in ("riya", "aman"):
        world.api(student).post(
            "/api/v1/groups/join", json={"code": created["join_code"]}
        )
    return created["group_id"]


def set_viva(world, group_id, **body):
    response = world.api("teacher").post(
        f"/api/v1/groups/{group_id}/assignments",
        json={"curriculum_selection": selection(), **body},
    )
    assert response.status_code == 201, response.text
    return response.json()


def conclude(world, student, session_id, report=None):
    """The examiner concludes, then the student's browser asks for the report."""
    world.evaluator.report = report or make_report()
    concluded = world.api(student).post(
        "/api/v1/viva/conclude-viva",
        json={
            "viva_session_id": session_id,
            "transcript": {
                "source": "gemini-live-v1",
                "turns": [
                    {"speaker": "examiner", "text": "What is speed?"},
                    {"speaker": "student", "text": "private words about speed"},
                ],
            },
        },
    )
    assert concluded.status_code == 200, concluded.text
    # The first call starts the writer and answers "pending".
    world.api(student).post(f"/api/v1/viva/{session_id}/feedback")
    return world.api(student).post(f"/api/v1/viva/{session_id}/feedback")


def start(world, student, group_id, assignment_id, **body):
    return world.api(student).post(
        f"/api/v1/groups/{group_id}/assignments/{assignment_id}/start",
        json=body or None,
    )


def test_a_set_viva_is_held_in_the_language_the_student_picks(world, group):
    viva = set_viva(world, group)
    # Clients that send no body keep getting English.
    assert start(world, "riya", group, viva["assignment_id"]).status_code == 200
    assert world.llm.create_ephemeral_token.await_args.args[0].language == "en"

    started = start(world, "riya", group, viva["assignment_id"], language="hinglish")
    assert started.status_code == 200
    assert world.llm.create_ephemeral_token.await_args.args[0].language == "hinglish"
    assert started.json()["language"] == "hinglish"

    refused = start(world, "riya", group, viva["assignment_id"], language="ta")
    assert refused.status_code == 422


def test_the_whole_loop_reaches_the_teacher(world, group):
    viva = set_viva(world, group, due_on="2099-01-01")
    assert viva["title"] == "Motion"
    assert viva["completed_count"] == 0
    # Teachers asked not to see a class average: it hid who needed help.
    assert "average_score" not in viva

    assigned = world.api("riya").get("/api/v1/groups/assigned").json()
    assert [(a["title"], a["status"], a["owner_name"]) for a in assigned] == [
        ("Motion", "pending", "Meera Sharma")
    ]

    started = start(world, "riya", group, viva["assignment_id"])
    assert started.status_code == 200
    assert started.json()["ephemeral_token"] == "ephemeral-token"
    session_id = started.json()["viva_session_id"]
    # The viva was built on the server, from the assignment, for this student.
    request = world.llm.create_ephemeral_token.await_args.args[0]
    assert request.student_name == "Riya Verma"
    assert request.topic == "Motion: Speed and velocity"
    stored = asyncio.run(world.sessions.get_session_for_user("riya", session_id))
    assert stored.assignment == AssignmentRef(
        group_id=group, assignment_id=viva["assignment_id"]
    )

    written = conclude(world, "riya", session_id, make_report(secure=2))
    assert written.status_code == 200
    assert written.json()["status"] == "ready"

    assigned = world.api("riya").get("/api/v1/groups/assigned").json()
    done = assigned[0]
    assert (done["status"], done["session_id"]) == ("done", session_id)
    assert not has_score(assigned)
    listed = world.api("teacher").get(f"/api/v1/groups/{group}/assignments").json()
    assert listed[0]["completed_count"] == 1
    results = asyncio.run(world.assignments.list_results(group, viva["assignment_id"]))
    assert [(r.student_id, r.feedback.progress.secure) for r in results] == [
        ("riya", 2)
    ]
    assert "private words" not in results[0].model_dump_json()


def test_only_the_first_finished_attempt_counts(world, group):
    viva = set_viva(world, group)
    first = start(world, "riya", group, viva["assignment_id"]).json()
    conclude(world, "riya", first["viva_session_id"], make_report(starting=1))
    again = start(world, "riya", group, viva["assignment_id"]).json()
    conclude(world, "riya", again["viva_session_id"], make_report(extending=1))

    done = world.api("riya").get("/api/v1/groups/assigned").json()[0]
    assert done["session_id"] == first["viva_session_id"]
    listed = world.api("teacher").get(f"/api/v1/groups/{group}/assignments").json()
    assert listed[0]["completed_count"] == 1
    results = asyncio.run(world.assignments.list_results(group, viva["assignment_id"]))
    assert [r.feedback.progress.starting for r in results] == [1]


def test_a_viva_must_fit_the_groups_class(world, group):
    response = world.api("teacher").post(
        f"/api/v1/groups/{group}/assignments",
        json={"curriculum_selection": selection(class_level=10)},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "This group is for Class 9. Pick a Class 9 chapter."
    )


@pytest.mark.parametrize(
    "body",
    [
        {"curriculum_selection": selection(), "due_on": "2000-01-01"},
        {
            "curriculum_selection": selection(
                chapters=[
                    {"id": "motion", "name": "Motion"},
                    {"id": "force", "name": "Force"},
                ]
            )
        },
        {"curriculum_selection": selection(), "owner_id": "x"},
    ],
)
def test_bad_requests_are_refused(world, group, body):
    response = world.api("teacher").post(
        f"/api/v1/groups/{group}/assignments", json=body
    )

    assert response.status_code == 422


def test_nobody_but_the_owner_sets_or_sees_the_groups_vivas(world, group):
    set_viva(world, group)

    for user in ("other-teacher", "riya"):
        assert (
            world.api(user)
            .post(
                f"/api/v1/groups/{group}/assignments",
                json={"curriculum_selection": selection()},
            )
            .status_code
            == 404
        )
        assert (
            world.api(user).get(f"/api/v1/groups/{group}/assignments").status_code
            == 404
        )


def test_only_students_in_the_group_can_start_its_vivas(world, group):
    viva = set_viva(world, group)

    assert start(world, "outsider", group, viva["assignment_id"]).status_code == 404
    assert start(world, "teacher", group, viva["assignment_id"]).status_code == 403
    assert world.api("outsider").get("/api/v1/groups/assigned").json() == []
    world.llm.create_ephemeral_token.assert_not_awaited()


def test_a_removed_viva_disappears_with_its_results(world, group):
    viva = set_viva(world, group)
    session = start(world, "riya", group, viva["assignment_id"]).json()
    conclude(world, "riya", session["viva_session_id"])

    response = world.api("teacher").delete(
        f"/api/v1/groups/{group}/assignments/{viva['assignment_id']}"
    )

    assert response.status_code == 204
    assert world.api("riya").get("/api/v1/groups/assigned").json() == []
    assert world.api("teacher").get(f"/api/v1/groups/{group}/assignments").json() == []
    assert start(world, "riya", group, viva["assignment_id"]).status_code == 404
    assert asyncio.run(world.assignments.list_completions("riya")) == []


def test_a_student_who_left_keeps_their_report_but_it_is_not_passed_on(world, group):
    viva = set_viva(world, group)
    session = start(world, "riya", group, viva["assignment_id"]).json()
    world.api("riya").delete(f"/api/v1/groups/joined/{group}")

    response = conclude(world, "riya", session["viva_session_id"])

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert response.json()["feedback"]["overview"] == "You explained speed clearly."
    listed = world.api("teacher").get(f"/api/v1/groups/{group}/assignments").json()
    assert listed[0]["completed_count"] == 0


def test_a_failure_to_pass_on_the_result_never_costs_the_student_their_report(
    world, group, caplog
):
    viva = set_viva(world, group)
    session = start(world, "riya", group, viva["assignment_id"]).json()
    working = world.assignments.record_result
    world.assignments.record_result = AsyncMock(side_effect=RuntimeError("down"))
    caplog.set_level(logging.INFO)

    response = conclude(world, "riya", session["viva_session_id"])

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert "event=assignment_result_record_failed" in caplog.text
    assert "Riya" not in caplog.text
    listed = world.api("teacher").get(f"/api/v1/groups/{group}/assignments").json()
    assert listed[0]["completed_count"] == 0

    # Asking for the report again passes the result on once storage is back.
    world.assignments.record_result = working
    again = world.api("riya").post(
        f"/api/v1/viva/{session['viva_session_id']}/feedback"
    )
    assert again.json()["status"] == "ready"
    listed = world.api("teacher").get(f"/api/v1/groups/{group}/assignments").json()
    assert listed[0]["completed_count"] == 1


def test_pending_vivas_come_first_soonest_due_first(world, group):
    later = set_viva(world, group, due_on="2099-12-31")
    sooner = set_viva(world, group, due_on="2099-01-01")
    undated = set_viva(world, group)
    finished = set_viva(world, group)
    session = start(world, "riya", group, finished["assignment_id"]).json()
    conclude(world, "riya", session["viva_session_id"])

    order = [
        a["assignment_id"]
        for a in world.api("riya").get("/api/v1/groups/assigned").json()
    ]

    assert order == [
        sooner["assignment_id"],
        later["assignment_id"],
        undated["assignment_id"],
        finished["assignment_id"],
    ]


def test_deleting_a_group_takes_its_vivas_and_results_with_it(world, group):
    viva = set_viva(world, group)
    session = start(world, "riya", group, viva["assignment_id"]).json()
    conclude(world, "riya", session["viva_session_id"])

    world.api("teacher").delete(f"/api/v1/groups/{group}")

    assert world.api("riya").get("/api/v1/groups/assigned").json() == []
    assert asyncio.run(world.assignments.list_completions("riya")) == []


def test_assigned_is_not_mistaken_for_a_group_id(world):
    response = world.api("riya").get("/api/v1/groups/assigned")

    assert response.status_code == 200
    assert response.json() == []


def test_due_dates_are_days_not_moments(world, group):
    today = datetime.datetime.now(datetime.UTC).date().isoformat()

    assert set_viva(world, group, due_on=today)["due_on"] == today


# ------------------------------------------------------- what the owner reads


def finish(world, student, group_id, assignment_id, report=None):
    session = start(world, student, group_id, assignment_id).json()
    written = conclude(world, student, session["viva_session_id"], report)
    assert written.json()["status"] == "ready"
    return session["viva_session_id"]


def test_the_owner_sees_who_has_done_a_viva_and_where_they_are(world, group):
    viva = set_viva(world, group)
    aid = viva["assignment_id"]
    finish(world, "riya", group, aid, make_report(building=1, secure=2))

    response = world.api("teacher").get(
        f"/api/v1/groups/{group}/assignments/{aid}/results"
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["assignment"]["completed_count"] == 1
    assert not has_score(body)
    assert [
        (s["name"], s["status"], s["progress"], s["in_group"]) for s in body["students"]
    ] == [
        ("Aman Gupta", "not_started", None, True),
        (
            "Riya Verma",
            "done",
            {"starting": 0, "building": 1, "secure": 2, "extending": 0},
            True,
        ),
    ]


def test_the_owner_reads_a_students_report_but_never_the_transcript(world, group):
    viva = set_viva(world, group)
    aid = viva["assignment_id"]
    finish(world, "riya", group, aid)

    response = world.api("teacher").get(
        f"/api/v1/groups/{group}/assignments/{aid}/results/riya"
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["student_name"], body["title"]) == ("Riya Verma", "Motion")
    assert [a["point"] for a in body["feedback"]["areas_to_work_on"]] == [
        "Velocity has a direction"
    ]
    assert not has_score(body)
    assert "transcript" not in response.text
    assert "private words" not in response.text
    missing = world.api("teacher").get(
        f"/api/v1/groups/{group}/assignments/{aid}/results/aman"
    )
    assert missing.status_code == 404


EARLIER_STAGES = {"c-osmosis": "starting"}


# Memory applies only to a chapter the catalog knows.
CATALOG_CHAPTER = selection(
    chapters=[{"id": "ch-04-describing-motion-around-us", "name": "Motion"}]
)


@pytest.fixture
def remembered(world):
    """Memory is on and holds the student's earlier stage on Osmosis."""
    earlier = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    observation = Observation(
        source="viva",
        source_id="earlier",
        at=earlier,
        stage="starting",
        support="independent",
    )
    world.memory.enabled = True
    world.memory.chapter.return_value = ChapterLearning(
        class_level=9,
        subject_id="science",
        subject_name="Science",
        chapter_id="ch-04-describing-motion-around-us",
        chapter_name="Motion",
        updated_at=earlier,
        concepts={
            "c-osmosis": ConceptLearning(
                key="c-osmosis", name="Osmosis", history=[observation]
            )
        },
    )


def keyed_report() -> VivaReport:
    report = make_report()
    finding = report.concepts[0].model_copy(
        update={"concept": "Osmosis", "concept_key": "c-osmosis"}
    )
    return report.model_copy(update={"concepts": [finding]})


def concept_keys(feedback) -> list[str | None]:
    return [finding["concept_key"] for finding in feedback["concepts"]]


def owners_copy(world, group_id, assignment_id, student="riya"):
    response = world.api("teacher").get(
        f"/api/v1/groups/{group_id}/assignments/{assignment_id}/results/{student}"
    )
    assert response.status_code == 200, response.text
    return response.json()["feedback"]


def test_the_teachers_copy_never_carries_earlier_stages(world, group, remembered):
    aid = set_viva(world, group, curriculum_selection=CATALOG_CHAPTER)["assignment_id"]

    session_id = finish(world, "riya", group, aid, keyed_report())

    # The saved report has both, so what is missing below was removed.
    saved = asyncio.run(world.sessions.get_session_for_user("riya", session_id))
    assert saved.feedback.previous_stages == EARLIER_STAGES
    assert saved.feedback.concepts[0].concept_key == "c-osmosis"
    copy = owners_copy(world, group, aid)
    assert copy["previous_stages"] is None
    # A remembered key can reveal an earlier viva and its language.
    assert concept_keys(copy) == [None]


def test_the_teachers_copy_made_on_a_retry_never_carries_them_either(
    world, group, remembered
):
    aid = set_viva(world, group, curriculum_selection=CATALOG_CHAPTER)["assignment_id"]
    working = world.assignments.record_result
    world.assignments.record_result = AsyncMock(side_effect=RuntimeError("down"))
    session_id = finish(world, "riya", group, aid, keyed_report())

    world.assignments.record_result = working
    world.api("riya").post(f"/api/v1/viva/{session_id}/feedback")

    copy = owners_copy(world, group, aid)
    assert copy["previous_stages"] is None
    assert concept_keys(copy) == [None]


def test_the_student_keeps_the_stage_change_in_their_own_report(
    world, group, remembered
):
    aid = set_viva(world, group, curriculum_selection=CATALOG_CHAPTER)["assignment_id"]
    session_id = finish(world, "riya", group, aid, keyed_report())

    again = world.api("riya").post(f"/api/v1/viva/{session_id}/feedback").json()

    assert again["feedback"]["previous_stages"] == EARLIER_STAGES
    assert concept_keys(again["feedback"]) == ["c-osmosis"]
    assert owners_copy(world, group, aid)["previous_stages"] is None


def test_the_teachers_copy_does_not_depend_on_the_students_own_vivas(
    world, group, remembered
):
    """Riya has a history on this chapter and Aman has none."""
    record = world.memory.chapter.return_value
    world.memory.chapter.side_effect = lambda user_id, chapter: (
        record if user_id == "riya" else None
    )

    async def reuse_a_listed_name(data):
        """What the prompt asks for when a listed concept is the same idea."""
        report = world.evaluator.report
        if not data.known_concepts:
            return report
        listed = data.known_concepts[0]
        first = report.concepts[0].model_copy(
            update={"concept": listed.name, "concept_key": listed.key}
        )
        return report.model_copy(update={"concepts": [first, *report.concepts[1:]]})

    world.evaluator.evaluate = reuse_a_listed_name
    speed = make_report().concepts[0].model_copy(update={"concept": "Speed"})
    # Not tested, and keyed like a concept only Riya's record holds.
    untested = speed.model_copy(
        update={"concept": "Velocity", "stage": None, "concept_key": "c-osmosis"}
    )
    report = make_report().model_copy(update={"concepts": [speed, untested]})
    aid = set_viva(world, group, curriculum_selection=CATALOG_CHAPTER)["assignment_id"]

    finish(world, "riya", group, aid, report)
    finish(world, "aman", group, aid, report)

    copy = owners_copy(world, group, aid)
    assert [f["concept"] for f in copy["concepts"]] == ["Speed", "Velocity"]
    assert copy == owners_copy(world, group, aid, "aman")


def test_a_student_who_left_after_finishing_stays_in_the_results(world, group):
    viva = set_viva(world, group)
    aid = viva["assignment_id"]
    finish(world, "riya", group, aid)
    world.api("riya").delete(f"/api/v1/groups/joined/{group}")

    students = (
        world.api("teacher")
        .get(f"/api/v1/groups/{group}/assignments/{aid}/results")
        .json()["students"]
    )

    assert [(s["name"], s["status"], s["in_group"]) for s in students] == [
        ("Aman Gupta", "not_started", True),
        ("Riya Verma", "done", False),
    ]
    # Done counts who is still in the group.
    listed = world.api("teacher").get(f"/api/v1/groups/{group}/assignments").json()
    assert listed[0]["completed_count"] == 0
    report = world.api("teacher").get(
        f"/api/v1/groups/{group}/assignments/{aid}/results/riya"
    )
    assert report.json()["in_group"] is False


def test_the_class_summary_adds_up_the_groups_vivas(world, group):
    first = set_viva(world, group)["assignment_id"]
    finish(world, "riya", group, first, make_report(secure=2, extending=1))
    finish(world, "aman", group, first, make_report(starting=1, building=1, secure=0))

    response = world.api("teacher").get(f"/api/v1/groups/{group}/summary")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert (body["completed"], body["expected"]) == (2, 2)
    assert body["progress"] == {
        "starting": 1,
        "building": 1,
        "secure": 2,
        "extending": 1,
    }
    assert not has_score(body)
    assert [(s["name"], s["needs_attention"]) for s in body["students"]] == [
        ("Aman Gupta", True),
        ("Riya Verma", False),
    ]


@pytest.mark.parametrize(
    "path",
    [
        "/summary",
        "/assignments/{aid}/results",
        "/assignments/{aid}/results/riya",
    ],
)
def test_only_the_owner_reads_results(world, group, path):
    aid = set_viva(world, group)["assignment_id"]
    finish(world, "riya", group, aid)
    url = f"/api/v1/groups/{group}" + path.format(aid=aid)

    for someone in ("other-teacher", "riya", "outsider"):
        assert world.api(someone).get(url).status_code == 404


def test_results_for_a_removed_viva_are_gone(world, group):
    aid = set_viva(world, group)["assignment_id"]
    finish(world, "riya", group, aid)
    world.api("teacher").delete(f"/api/v1/groups/{group}/assignments/{aid}")

    for path in (f"/assignments/{aid}/results", f"/assignments/{aid}/results/riya"):
        response = world.api("teacher").get(f"/api/v1/groups/{group}{path}")
        assert response.status_code == 404


def test_an_old_result_still_lists_as_done_without_feedback(world, group):
    """A result written before AMBRACE-91 counts as done; its old report is not shown."""
    aid = set_viva(world, group)["assignment_id"]
    old_result = {
        "assignment_id": aid,
        "student_id": "riya",
        "student_name": "Riya Verma",
        "session_id": "old-session",
        "feedback": {"score": 3, "summary": "Clear on speed.", "strong_points": []},
        "completed_at": "2026-11-01T00:00:00Z",
    }
    client = world.assignments.client
    client.put_item(
        TableName=TABLE,
        Item={
            "pk": {"S": f"GROUP#{group}"},
            "sk": {"S": f"RESULT#{aid}#riya"},
            "student_id": {"S": "riya"},
            "data": {"S": json.dumps(old_result)},
        },
    )
    client.put_item(
        TableName=TABLE,
        Item={
            "pk": {"S": "USER#riya"},
            "sk": {"S": f"DONE#{group}#{aid}"},
            "data": {
                "S": json.dumps(
                    {
                        "group_id": group,
                        "assignment_id": aid,
                        "session_id": "old-session",
                        "score": 3,
                        "completed_at": "2026-11-01T00:00:00Z",
                    }
                )
            },
        },
    )
    teacher = world.api("teacher")

    results = teacher.get(f"/api/v1/groups/{group}/assignments/{aid}/results")
    report = teacher.get(f"/api/v1/groups/{group}/assignments/{aid}/results/riya")
    summary = teacher.get(f"/api/v1/groups/{group}/summary")
    assigned = world.api("riya").get("/api/v1/groups/assigned")

    assert all(r.status_code == 200 for r in (results, report, summary, assigned))
    rows = {s["name"]: s for s in results.json()["students"]}
    assert (rows["Riya Verma"]["status"], rows["Riya Verma"]["progress"]) == (
        "done",
        None,
    )
    assert report.json()["feedback"] is None
    assert summary.json()["completed"] == 1
    assert assigned.json()[0]["status"] == "done"
    for body in (results.json(), report.json(), summary.json(), assigned.json()):
        assert not has_score(body)


# ---------------------------------------------------------------- catalog scope

SCIENCE = [
    "ch-01-exploration-entering-the-world-of-secondary-science",
    "ch-02-cell-the-building-block-of-life",
    "ch-03-tissues-in-action",
    "ch-04-describing-motion-around-us",
]


@pytest.fixture
def complete_topics(monkeypatch):
    """Class 9 Science as it will be once its real NCERT topics are imported."""
    from app.curriculum import catalog

    science = catalog.subject(9, "science").model_copy(update={"topics_complete": True})
    monkeypatch.setattr(catalog, "subject", lambda level, subject_id: science)


def scope(chapter_id, **picks):
    return {"subject_id": "science", "chapter_id": chapter_id, **picks}


def start_practice(world, student, **body):
    return world.api(student).post(
        "/api/v1/viva/start",
        json={"student_name": "Riya", "topic": "x", "class_level": "9", **body},
    )


def stored(world, student, response):
    return asyncio.run(
        world.sessions.get_session_for_user(student, response.json()["viva_session_id"])
    )


def test_a_whole_chapter_is_narrowed_to_topics_the_examiner_and_record_share(
    world, complete_topics
):
    from app.curriculum import catalog

    response = start_practice(world, "riya", curriculum_scope=scope(SCIENCE[1]))
    assert response.status_code == 200, response.text

    session = stored(world, "riya", response)
    plan = session.curriculum_selection
    # Five-minute viva: three ideas, drawn from the chapter's own topics.
    [chapter] = plan.chapters
    source = catalog.subject(9, "science").chapter(SCIENCE[1])
    assert chapter.id == SCIENCE[1]
    assert len(chapter.topics) == 3
    assert {t.id for t in chapter.topics} <= {t.id for t in source.active_topics}
    assert plan.catalog_version == catalog.manifest().catalog_version
    # The title is what the student chose, not the topics drawn for them.
    assert session.title == source.name
    sent = world.llm.create_ephemeral_token.await_args.args[0]
    assert sent.curriculum_selection == plan
    assert sent.curriculum_scope is None


def test_one_chapter_with_picks_keeps_todays_title_and_topics(world):
    response = start_practice(
        world,
        "riya",
        curriculum_scope=scope(SCIENCE[1], custom_topics=["Stem cells"]),
    )
    session = stored(world, "riya", response)
    chapter = session.curriculum_selection.chapters[0]
    assert [(t.id, t.name) for t in chapter.topics] == [
        ("custom-topic-1", "Stem cells")
    ]
    assert session.title == f"{chapter.name}: Stem cells"


def test_an_unknown_chapter_is_refused_before_a_token_is_minted(world):
    response = start_practice(
        world, "riya", curriculum_scope=scope("ch-99-not-in-the-catalog")
    )
    assert response.status_code == 422
    assert "no longer available" in response.json()["detail"]
    world.llm.create_ephemeral_token.assert_not_awaited()


def test_a_released_app_with_ids_the_catalog_lacks_starts_exactly_as_before(world):
    old = selection()  # chapter "motion": not a catalog ID
    response = start_practice(world, "riya", curriculum_selection=old)
    assert response.status_code == 200, response.text
    session = stored(world, "riya", response)
    saved = session.curriculum_selection.model_dump(exclude_none=True)
    assert saved == old
    assert session.title == "Motion: Speed and velocity"


def test_a_released_app_choosing_a_whole_chapter_gets_the_catalog_topics(
    world, complete_topics
):
    old = selection(chapters=[{"id": SCIENCE[1], "name": "Cells!!", "topics": []}])
    session = stored(
        world, "riya", start_practice(world, "riya", curriculum_selection=old)
    )
    chapter = session.curriculum_selection.chapters[0]
    assert chapter.name == "Cell: The Building Block of Life"
    assert len(chapter.topics) == 3
    # The title is what the student chose, not the topics drawn for them.
    assert session.title == "Cell: The Building Block of Life"


def test_a_teacher_sets_a_chapter_by_id_and_each_student_gets_its_topics(
    world, group, complete_topics
):
    created = world.api("teacher").post(
        f"/api/v1/groups/{group}/assignments",
        json={"curriculum_scope": scope(SCIENCE[1])},
    )
    assert created.status_code == 201, created.text
    viva = created.json()
    assert viva["title"] == "Cell: The Building Block of Life"
    # The set viva keeps the whole chapter; topics are drawn per student.
    [chapter] = viva["curriculum_selection"]["chapters"]
    assert (chapter["id"], chapter["topics"]) == (SCIENCE[1], [])

    for student in ("riya", "aman"):
        started = start(world, student, group, viva["assignment_id"])
        assert started.status_code == 200, started.text
        [planned] = stored(world, student, started).curriculum_selection.chapters
        assert planned.id == SCIENCE[1]
        assert len(planned.topics) == 3


def test_a_set_viva_needs_one_scope_and_valid_ids(world, group):
    post = lambda body: world.api("teacher").post(  # noqa: E731
        f"/api/v1/groups/{group}/assignments", json=body
    )
    assert post({}).status_code == 422
    assert (
        post(
            {
                "curriculum_scope": scope(SCIENCE[1]),
                "curriculum_selection": selection(),
            }
        ).status_code
        == 422
    )
    assert post({"curriculum_scope": scope("ch-99-nope")}).status_code == 422


def test_a_whole_chapter_stays_whole_until_its_real_topics_are_imported(
    world, monkeypatch
):
    """A subject's loose topic names must not narrow a viva."""
    from app.curriculum import catalog

    loose = catalog.subject(9, "science").model_copy(update={"topics_complete": False})
    monkeypatch.setattr(catalog, "subject", lambda level, subject_id: loose)
    old = selection(chapters=[{"id": SCIENCE[1], "name": "Cells!!", "topics": []}])
    session = stored(
        world, "riya", start_practice(world, "riya", curriculum_selection=old)
    )
    chapter = session.curriculum_selection.chapters[0]
    assert chapter.name == "Cell: The Building Block of Life"
    assert chapter.topics == []


@pytest.mark.parametrize(
    "picked,expected",
    [
        ([], ["t-2-0", "t-2-1", "t-2-2"]),
        # A topic the teacher picked before the import is retired, not lost.
        ([{"id": "nucleus", "name": "Nucleus"}], ["nucleus"]),
    ],
)
def test_a_set_viva_stored_before_this_change_is_planned_from_the_catalog(
    world, group, complete_topics, picked, expected
):
    """Stored with the old shape: it must start, draw its topics
    from the catalog, and keep any topics the teacher picked."""
    viva = set_viva(
        world,
        group,
        curriculum_selection=selection(
            chapters=[{"id": SCIENCE[1], "name": "Cells", "topics": picked}]
        ),
    )
    started = start(world, "riya", group, viva["assignment_id"])
    assert started.status_code == 200, started.text
    plan = stored(world, "riya", started).curriculum_selection
    assert plan.chapters[0].name == "Cell: The Building Block of Life"
    topic_ids = [t.id for t in plan.chapters[0].topics]
    assert len(topic_ids) == len(expected)
    assert set(topic_ids) <= {"nucleus", *(f"t-2-{n}" for n in range(6))}
    if picked:
        assert topic_ids == expected


def test_a_set_viva_the_catalog_does_not_know_still_starts(world, group):
    viva = set_viva(world, group)  # the old shape, a chapter ID of the app's own
    started = start(world, "riya", group, viva["assignment_id"])
    assert started.status_code == 200, started.text
    plan = stored(world, "riya", started).curriculum_selection
    assert [c.id for c in plan.chapters] == ["motion"]
