"""The AI class insight through the HTTP API, over a moto table.

The generator is faked: these tests pin what the service promises whatever
model sits behind it. Names never leave the backend, the model's output is
checked against the class, and an insight is only rebuilt when results change.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.api.deps import (
    get_assignment_service,
    get_class_insight_service,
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
from app.db.insight_repository import InsightRepository
from app.db.profile_repository import ProfileRepository, UserProfile
from app.db.session_repository import SessionRepository
from app.db.transcript_repository import TranscriptRepository
from app.domain.class_insight import (
    GapDraft,
    InsightDraft,
    InsightInput,
    SuggestionDraft,
    SupportDraft,
    ThemeDraft,
)
from app.evaluation.contracts import EvidencedPoint, GapPoint
from app.interfaces.insight_generator import InsightGenerationFailed
from app.main import app
from app.services.assignment_service import (
    AssignmentResultRecorder,
    AssignmentService,
)
from app.services.class_insight_service import ClassInsightService
from app.services.group_service import GroupService
from app.services.viva_feedback_service import VivaFeedbackService
from app.services.viva_service import VivaService
from tests.fakes import with_inline_writer
from tests.test_assignment_api import TOKEN, FakeEvaluator, make_report, selection

TABLE = "test-sessions"
PROFILES = {
    "teacher": UserProfile(name="Meera Sharma", account_type="teacher"),
    "other-teacher": UserProfile(name="Arun Rao", account_type="teacher"),
    "riya": UserProfile(name="Riya Verma", class_level=9),
    "aman": UserProfile(name="Aman Gupta", class_level=9),
    "zoya": UserProfile(name="Zoya Khan", class_level=9),
    "dev": UserProfile(name="Dev Patel", class_level=9),
    "sita": UserProfile(name="सीता वर्मा", class_level=9),
}


def draft(**overrides) -> InsightDraft:
    base = {
        "overview": "Most of the class can define speed.",
        "strengths": [ThemeDraft(point="Defines speed", student_refs=["S1", "S2"])],
        "gaps": [
            GapDraft(
                point="Velocity has a direction",
                misconception="Treats velocity as speed",
                student_refs=["S1", "S2", "S3"],
            )
        ],
        "students_to_support": [
            SupportDraft(student_ref="S3", reason="Velocity not secure yet")
        ],
        "suggestions": [
            SuggestionDraft(
                action="Walk the class around the room and compare paths",
                addresses="Velocity has a direction",
            )
        ],
        "coverage_note": "One short viva on Motion.",
    }
    return InsightDraft(**{**base, **overrides})


class FakeGenerator:
    id = "fake:prompt-v1"

    def __init__(self):
        self.inputs: list[InsightInput] = []
        self.result: InsightDraft | Exception = draft()
        # Runs while the model "thinks": what other requests do meanwhile.
        self.meanwhile = None

    async def generate(self, data: InsightInput) -> InsightDraft:
        self.inputs.append(data)
        if self.meanwhile is not None:
            await self.meanwhile()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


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
        insights = InsightRepository(client, TABLE)
        llm = SimpleNamespace(create_ephemeral_token=AsyncMock(return_value=TOKEN))
        sessions = SessionRepository(client, TABLE)
        transcripts = TranscriptRepository(client, TABLE)
        viva = VivaService(llm, sessions, profiles, transcripts)
        evaluator = FakeEvaluator()
        generator = FakeGenerator()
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
                    starter=starter,
                )
            )
        )
        app.dependency_overrides[get_assignment_service] = lambda: AssignmentService(
            groups, assignments, profiles, viva
        )
        app.dependency_overrides[get_class_insight_service] = lambda: (
            ClassInsightService(groups, assignments, insights, generator)
        )
        for limiter in (assignment_limiter, group_limiter, viva_limiter):
            limiter.reset()

        def as_user(user_id):
            identity.user_id = user_id
            return TestClient(app)

        yield SimpleNamespace(
            api=as_user,
            generator=generator,
            insights=insights,
            evaluator=evaluator,
            assignments=assignments,
            client=client,
        )
        app.dependency_overrides.clear()


@pytest.fixture
def viva(world):
    """A Class 9 group with four students and one set viva. Returns its paths."""
    group = (
        world.api("teacher")
        .post("/api/v1/groups", json={"name": "9-A", "class_level": 9})
        .json()
    )
    for student in ("riya", "aman", "zoya", "dev"):
        world.api(student).post(
            "/api/v1/groups/join", json={"code": group["join_code"]}
        )
    assignment = (
        world.api("teacher")
        .post(
            f"/api/v1/groups/{group['group_id']}/assignments",
            json={"curriculum_selection": selection()},
        )
        .json()
    )
    base = (
        f"/api/v1/groups/{group['group_id']}/assignments/{assignment['assignment_id']}"
    )
    return SimpleNamespace(
        group_id=group["group_id"],
        assignment_id=assignment["assignment_id"],
        base=base,
        insight=f"{base}/insight",
    )


def finish(world, viva, student, summary="Clear on speed.", starting=0):
    """Start, conclude and write the report, whose overview is `summary`."""
    world.evaluator.report = make_report(starting=starting).model_copy(
        update={
            "overview": summary,
            "strengths": [EvidencedPoint(point="Defined speed", turn_refs=["T2"])],
            "areas_to_work_on": [
                GapPoint(
                    point="Velocity has a direction",
                    misconception="Velocity is the same as speed",
                    turn_refs=["T2"],
                )
            ],
        }
    )
    started = world.api(student).post(f"{viva.base}/start").json()
    session_id = started["viva_session_id"]
    response = world.api(student).post(
        "/api/v1/viva/conclude-viva",
        json={
            "viva_session_id": session_id,
            "transcript": {
                "source": "gemini-live-v1",
                "turns": [
                    {"speaker": "examiner", "text": "What is speed?"},
                    {"speaker": "student", "text": "private spoken words"},
                ],
            },
        },
    )
    assert response.status_code == 200, response.text
    # The first call starts the writer and answers "pending".
    world.api(student).post(f"/api/v1/viva/{session_id}/feedback")
    written = world.api(student).post(f"/api/v1/viva/{session_id}/feedback")
    assert written.json()["status"] == "ready", written.text


def teacher(world):
    return world.api("teacher")


def test_fewer_than_three_results_is_not_enough_for_an_insight(world, viva):
    finish(world, viva, "riya")
    finish(world, viva, "aman")

    read = teacher(world).get(viva.insight).json()
    assert (read["status"], read["results_count"], read["member_count"]) == (
        "not_enough_results",
        2,
        4,
    )
    assert read["min_results"] == 3 and read["insight"] is None

    response = teacher(world).post(viva.insight)
    assert response.status_code == 409
    assert world.generator.inputs == []


def small_viva(world, students):
    """A group with only `students` in it, and one set viva."""
    group = (
        world.api("teacher")
        .post("/api/v1/groups", json={"name": "Home", "class_level": 9})
        .json()
    )
    for student in students:
        world.api(student).post(
            "/api/v1/groups/join", json={"code": group["join_code"]}
        )
    assignment = (
        world.api("teacher")
        .post(
            f"/api/v1/groups/{group['group_id']}/assignments",
            json={"curriculum_selection": selection()},
        )
        .json()
    )
    base = (
        f"/api/v1/groups/{group['group_id']}/assignments/{assignment['assignment_id']}"
    )
    return SimpleNamespace(
        group_id=group["group_id"], base=base, insight=f"{base}/insight"
    )


@pytest.mark.parametrize("students", [["riya"], ["riya", "aman"]])
def test_a_group_smaller_than_three_needs_everyone_to_finish(world, students):
    small = small_viva(world, students)
    waiting = teacher(world).get(small.insight).json()
    assert (waiting["status"], waiting["min_results"]) == (
        "not_enough_results",
        len(students),
    )

    for student in students:
        finish(world, small, student)

    assert teacher(world).get(small.insight).json()["status"] == "ready_to_generate"
    response = teacher(world).post(small.insight)
    assert response.status_code == 200, response.text
    assert response.json()["insight"]["based_on"] == len(students)
    assert len(world.generator.inputs[0].students) == len(students)


def test_the_minimum_follows_the_group_as_students_leave(world, viva):
    finish(world, viva, "riya")
    finish(world, viva, "aman")
    for student in ("zoya", "dev"):
        world.api(student).delete(f"/api/v1/groups/joined/{viva.group_id}")

    body = teacher(world).get(viva.insight).json()

    assert (body["status"], body["min_results"]) == ("ready_to_generate", 2)


def test_a_group_of_three_or_more_still_needs_three(world, viva):
    finish(world, viva, "riya")
    finish(world, viva, "aman")

    response = teacher(world).post(viva.insight)

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "A class insight needs 3 students to finish this viva."
    )


def test_the_insight_is_written_from_reports_named_and_counted_by_the_server(
    world, viva
):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    assert teacher(world).get(viva.insight).json()["status"] == "ready_to_generate"

    response = teacher(world).post(viva.insight)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["is_stale"], body["new_results"]) == (
        "ready",
        False,
        0,
    )
    insight = body["insight"]
    assert insight["based_on"] == 3
    assert insight["generator_id"] == "fake:prompt-v1"
    gap = insight["gaps"][0]
    assert gap["student_count"] == 3
    assert sorted(s["name"] for s in gap["students"]) == [
        "Aman Gupta",
        "Riya Verma",
        "Zoya Khan",
    ]
    [support] = insight["students_to_support"]
    assert support["student"]["name"] in {"Aman Gupta", "Riya Verma", "Zoya Khan"}
    # The same insight is there on the next read, without another model call.
    assert teacher(world).get(viva.insight).json()["insight"] == insight
    assert len(world.generator.inputs) == 1


def test_the_model_sees_pseudonyms_and_reports_never_names_or_transcripts(world, viva):
    finish(
        world, viva, "riya", summary="Riya Verma explained speed; Riya mixed up units."
    )
    finish(world, viva, "aman")
    finish(world, viva, "zoya")

    teacher(world).post(viva.insight)

    [sent] = world.generator.inputs
    assert sorted(s.ref for s in sent.students) == ["S1", "S2", "S3"]
    assert sent.chapter == "Motion" and sent.class_level == 9
    text = sent.model_dump_json()
    for secret in ("Riya", "Verma", "Aman", "Zoya", "riya", "private spoken words"):
        assert secret not in text
    riya = next(s for s in sent.students if "explained" in s.summary)
    assert riya.summary == f"{riya.ref} explained speed; {riya.ref} mixed up units."


def test_the_model_reads_stages_and_misconceptions_and_never_a_score(world, viva):
    finish(world, viva, "riya", starting=1)
    finish(world, viva, "aman")
    finish(world, viva, "zoya")

    teacher(world).post(viva.insight)

    [sent] = world.generator.inputs
    assert sorted(s.progress.starting for s in sent.students) == [0, 0, 1]
    assert all(s.progress.secure == 1 for s in sent.students)
    assert sent.students[0].strong_points == ["Defined speed"]
    assert sent.students[0].areas_of_improvement == [
        "Velocity has a direction (misconception: Velocity is the same as speed)"
    ]
    assert "score" not in sent.model_dump_json()


def test_a_classmate_named_in_a_report_gets_their_own_ref_or_none(world, viva):
    finish(world, viva, "aman")
    finish(world, viva, "zoya")
    finish(
        world,
        viva,
        "riya",
        summary="Riya explained speed after Aman's hint; Dev Patel was not asked.",
    )

    teacher(world).post(viva.insight)

    # Refs follow the order students finished: Aman S1, Zoya S2, Riya S3.
    # Aman finished, so he keeps his own ref; Dev did not, so he gets none.
    riya = world.generator.inputs[0].students[2]
    assert riya.summary == (
        "S3 explained speed after S1's hint; a classmate was not asked."
    )


def test_names_in_hindi_are_taken_out_too(world):
    small = small_viva(world, ["sita", "riya", "aman"])
    finish(world, small, "sita", summary="सीता ने गति को अच्छी तरह समझाया।")
    finish(world, small, "riya")
    finish(world, small, "aman")

    teacher(world).post(small.insight)

    text = world.generator.inputs[0].model_dump_json()
    assert "सीता" not in text and "वर्मा" not in text


def test_a_new_model_or_prompt_makes_the_insight_refreshable(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    teacher(world).post(viva.insight)

    world.generator.id = "fake:prompt-v2"
    stale = teacher(world).get(viva.insight).json()
    assert (stale["is_stale"], stale["new_results"]) == (True, 0)

    fresh = teacher(world).post(viva.insight).json()
    assert fresh["is_stale"] is False
    assert fresh["insight"]["generator_id"] == "fake:prompt-v2"
    assert len(world.generator.inputs) == 2


def test_a_saved_insight_in_an_old_shape_is_written_again(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    world.insights.client.put_item(
        TableName=TABLE,
        Item={
            "pk": {"S": f"GROUP#{viva.group_id}"},
            "sk": {"S": f"INSIGHT#{viva.assignment_id}"},
            "data": {"S": '{"assignment_id": "old", "summary": "v0 shape"}'},
        },
    )

    assert teacher(world).get(viva.insight).json()["status"] == "ready_to_generate"
    assert teacher(world).post(viva.insight).status_code == 200


def test_asking_again_without_new_results_reuses_the_insight(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    first = teacher(world).post(viva.insight).json()

    second = teacher(world).post(viva.insight).json()

    assert second == first
    assert len(world.generator.inputs) == 1


def test_a_new_result_marks_the_insight_stale_until_it_is_refreshed(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    teacher(world).post(viva.insight)

    finish(world, viva, "dev")
    stale = teacher(world).get(viva.insight).json()
    assert (stale["status"], stale["is_stale"], stale["new_results"]) == (
        "ready",
        True,
        1,
    )
    assert stale["insight"]["based_on"] == 3

    fresh = teacher(world).post(viva.insight).json()
    assert (fresh["is_stale"], fresh["insight"]["based_on"]) == (False, 4)
    assert len(world.generator.inputs) == 2
    assert len(world.generator.inputs[1].students) == 4


def test_made_up_students_are_dropped_and_empty_themes_go_with_them(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    world.generator.result = draft(
        strengths=[
            ThemeDraft(point="Real", student_refs=["S1", "S1", "S9"]),
            ThemeDraft(point="Invented", student_refs=["S7"]),
        ],
        students_to_support=[
            SupportDraft(student_ref="S8", reason="Nobody"),
            SupportDraft(student_ref="S2", reason="Real"),
            SupportDraft(student_ref="S2", reason="Twice"),
        ],
    )

    insight = teacher(world).post(viva.insight).json()["insight"]

    assert [(t["point"], t["student_count"]) for t in insight["strengths"]] == [
        ("Real", 1)
    ]
    assert [s["reason"] for s in insight["students_to_support"]] == ["Real"]


def test_refs_in_written_text_read_as_names(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    world.generator.result = draft(
        overview="S1 and S2 explained speed well; S9 is not a student.",
    )

    insight = teacher(world).post(viva.insight).json()["insight"]

    refs = {s.ref for s in world.generator.inputs[0].students}
    assert refs == {"S1", "S2", "S3"}
    overview = insight["overview"]
    assert "S1" not in overview and "S2" not in overview
    assert overview.endswith("S9 is not a student.")
    assert sum(n in overview for n in ("Riya Verma", "Aman Gupta", "Zoya Khan")) == 2


def test_a_generator_failure_is_a_retryable_error_and_nothing_is_saved(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    world.generator.result = InsightGenerationFailed("model said no")

    response = teacher(world).post(viva.insight)

    assert response.status_code == 503
    assert "model said no" not in response.text
    assert teacher(world).get(viva.insight).json()["insight"] is None


def test_students_who_left_are_not_part_of_the_class_insight(world, viva):
    for student in ("riya", "aman", "zoya", "dev"):
        finish(world, viva, student)
    world.api("dev").delete(f"/api/v1/groups/joined/{viva.group_id}")

    body = teacher(world).post(viva.insight).json()

    assert body["results_count"] == 3 and body["member_count"] == 3
    assert len(world.generator.inputs[0].students) == 3


@pytest.mark.parametrize("user", ["other-teacher", "riya"])
def test_only_the_owner_reads_or_generates_the_insight(world, viva, user):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)

    assert world.api(user).get(viva.insight).status_code == 404
    assert world.api(user).post(viva.insight).status_code == 404
    assert world.generator.inputs == []


def test_removing_the_viva_removes_its_insight(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    teacher(world).post(viva.insight)

    assert teacher(world).delete(viva.base).status_code == 204

    assert teacher(world).get(viva.insight).status_code == 404
    stored = asyncio.run(world.insights.get(viva.group_id, viva.assignment_id))
    assert stored is None


# ------------------------------- results removed while the insight is written


def stored_insight(world, viva):
    return asyncio.run(world.insights.get(viva.group_id, viva.assignment_id))


def test_a_result_removed_while_the_insight_is_written_stops_the_save(world, viva):
    """The account-deletion race: the teacher's insight read Dev's report; Dev
    deleted their account during the model call. The insight may describe
    Dev, so it must not be saved after Dev's data is gone."""
    for student in ("riya", "aman", "zoya", "dev"):
        finish(world, viva, student)

    async def dev_deletes_their_account():
        # What account deletion does to each of Dev's results.
        await world.assignments.delete_student_result(
            viva.group_id, viva.assignment_id, "dev"
        )

    world.generator.meanwhile = dev_deletes_their_account

    response = teacher(world).post(viva.insight)

    assert response.status_code == 503
    assert stored_insight(world, viva) is None

    # Asking again builds it from the results that are left.
    world.generator.meanwhile = None
    response = teacher(world).post(viva.insight)
    assert response.status_code == 200
    assert len(world.generator.inputs[-1].students) == 3
    assert len(stored_insight(world, viva).source_session_ids) == 3


def test_a_result_added_while_the_insight_is_written_does_not_stop_it(world, viva):
    """New results leak nothing: the insight is saved, and later marked stale."""
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    world.generator.meanwhile = lambda: asyncio.to_thread(finish, world, viva, "dev")

    response = teacher(world).post(viva.insight)

    assert response.status_code == 200
    assert stored_insight(world, viva) is not None
    assert teacher(world).get(viva.insight).json()["is_stale"] is True


def test_the_viva_deleted_while_the_insight_is_written_is_a_404(world, viva):
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)

    async def teacher_deletes_the_viva():
        await world.assignments.delete_assignment(viva.group_id, viva.assignment_id)

    world.generator.meanwhile = teacher_deletes_the_viva

    assert teacher(world).post(viva.insight).status_code == 404
    assert stored_insight(world, viva) is None


def test_removals_are_counted_and_an_insight_from_before_cannot_be_saved(world, viva):
    for student in ("riya", "aman", "zoya", "dev"):
        finish(world, viva, student)
    before = asyncio.run(
        world.assignments.get_assignment(viva.group_id, viva.assignment_id)
    )
    assert before.result_removals == 0

    for student in ("dev", "dev"):  # A retried deletion counts again: harmless.
        asyncio.run(
            world.assignments.delete_student_result(
                viva.group_id, viva.assignment_id, student
            )
        )

    after = asyncio.run(
        world.assignments.get_assignment(viva.group_id, viva.assignment_id)
    )
    assert after.result_removals == 2
    # The count is the item's own attribute, never part of the stored viva.
    assert "result_removals" not in after.model_dump_json()

    # Generated once the removals are done, it saves against the new count.
    assert teacher(world).post(viva.insight).status_code == 200


def test_a_result_of_a_viva_already_gone_is_still_removed(world, viva):
    """Account deletion after a half-finished viva delete: nothing to fence."""
    for student in ("riya", "aman", "zoya"):
        finish(world, viva, student)
    assignment_key = {
        "pk": {"S": f"GROUP#{viva.group_id}"},
        "sk": {"S": f"ASSIGN#{viva.assignment_id}"},
    }
    world.client.delete_item(TableName=TABLE, Key=assignment_key)

    asyncio.run(
        world.assignments.delete_student_result(
            viva.group_id, viva.assignment_id, "riya"
        )
    )

    result = asyncio.run(
        world.assignments.get_result(viva.group_id, viva.assignment_id, "riya")
    )
    assert result is None
    # And the removal did not bring the viva back as an empty item.
    assert "Item" not in world.client.get_item(TableName=TABLE, Key=assignment_key)
