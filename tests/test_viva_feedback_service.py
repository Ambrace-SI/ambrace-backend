"""Feedback is written from the saved transcript, once, behind a lease."""

import asyncio
import datetime
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.api.deps import get_viva_feedback_service
from app.core.auth import get_current_user
from app.db.models import AssignmentRef, VivaSession, new_session_id, utc_now
from app.db.session_repository import SessionConflict, SessionRepository
from app.db.transcript_repository import TranscriptRepository
from app.domain.curriculum import CurriculumSelection
from app.evaluation.contracts import (
    EvaluationInput,
    StageCounts,
    Transcript,
    VivaReport,
)
from app.evaluation.ports import EvaluationFailed
from app.main import app
from app.services import viva_feedback_service
from app.services.viva_feedback_service import (
    FeedbackFailed,
    FeedbackUnavailable,
    VivaFeedbackService,
    evaluation_input,
)

TRANSCRIPT = Transcript(
    source="gemini-live-v1",
    turns=[
        {"speaker": "examiner", "text": "Why do leaves need light?"},
        {"speaker": "student", "text": "Light gives the energy to make food."},
    ],
)
REPORT = VivaReport(
    overview="You explained why leaves need light.",
    next_goal="Explain why a plant kept in the dark turns pale.",
    concepts=[],
    strengths=[],
    areas_to_work_on=[],
    next_steps=[],
    coverage_note="One short session on photosynthesis.",
    evidence_status="assessed",
    progress=StageCounts(secure=1),
    generator_id="fake-model:prompt-v4",
)


class FakeEvaluator:
    """Returns REPORT, or runs `behaviour` first, and records what it was given."""

    id = "fake-model:prompt-v4"

    def __init__(self, behaviour=None):
        self.behaviour = behaviour
        self.inputs: list[EvaluationInput] = []

    async def evaluate(self, data: EvaluationInput) -> VivaReport:
        self.inputs.append(data)
        if self.behaviour is not None:
            await self.behaviour()
        return REPORT


@pytest.fixture
def repository():
    with mock_aws():
        client = boto3.client("dynamodb", region_name="ap-south-1")
        client.create_table(
            TableName="test-sessions",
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
        yield SessionRepository(client, "test-sessions")
        client.close()


def concluded(**changes) -> VivaSession:
    values = dict(
        id=new_session_id(utc_now()),
        user_id="owner",
        student_name="Riya Sharma",
        title="Nutrition in Plants",
        topic="Nutrition in Plants: Photosynthesis",
        class_level="7",
        status="completed",
    )
    return VivaSession(**(values | changes))


def transcripts(repository) -> TranscriptRepository:
    """The transcript items, in the same table as the sessions."""
    return TranscriptRepository(repository.client, repository.table_name)


def feedback_service(repository, evaluator, results=None) -> VivaFeedbackService:
    return VivaFeedbackService(repository, transcripts(repository), evaluator, results)


def saved(
    repository, session: VivaSession, transcript: Transcript | None = TRANSCRIPT
) -> VivaSession:
    """Store a session and, as concluding does, its transcript item."""
    asyncio.run(repository.create_session(session))
    if transcript is not None:
        asyncio.run(transcripts(repository).save("owner", session.id, transcript))
    return session


def reload(repository, session: VivaSession) -> VivaSession:
    return asyncio.run(repository.get_session_for_user("owner", session.id))


def test_the_report_is_written_saved_and_returned(repository):
    session = saved(repository, concluded())
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)

    result = asyncio.run(service.generate(session.id, "owner"))

    assert result == {"status": "ready", "feedback": REPORT}
    stored = reload(repository, session)
    assert stored.feedback == REPORT
    assert stored.feedback_lease_until is None
    assert evaluator.inputs[0].transcript == TRANSCRIPT


def test_asking_again_returns_the_saved_report_without_evaluating(repository):
    session = saved(repository, concluded())
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)
    first = asyncio.run(service.generate(session.id, "owner"))

    assert asyncio.run(service.generate(session.id, "owner")) == first
    assert len(evaluator.inputs) == 1


def test_another_live_lease_means_pending_and_no_second_evaluation(repository):
    lease = utc_now() + datetime.timedelta(seconds=30)
    session = saved(repository, concluded(feedback_lease_until=lease))
    evaluator = FakeEvaluator()

    # Losing the lease means no transcript read and no evaluation.
    store = SimpleNamespace(get=AsyncMock())
    result = asyncio.run(
        VivaFeedbackService(repository, store, evaluator).generate(session.id, "owner")
    )

    assert result == {"status": "pending", "feedback": None}
    store.get.assert_not_awaited()
    assert evaluator.inputs == []


def test_a_stale_lease_is_taken_over(repository):
    lease = utc_now() - datetime.timedelta(seconds=1)
    session = saved(repository, concluded(feedback_lease_until=lease))

    result = asyncio.run(
        feedback_service(repository, FakeEvaluator()).generate(session.id, "owner")
    )

    assert result["status"] == "ready"


def test_losing_the_lease_race_returns_the_winners_state():
    session = concluded()
    winner = session.model_copy(
        update={"feedback_lease_until": utc_now() + datetime.timedelta(seconds=30)}
    )
    repository = SimpleNamespace(
        get_session_for_user=AsyncMock(side_effect=[session, winner]),
        update_session=AsyncMock(side_effect=SessionConflict()),
    )
    evaluator = FakeEvaluator()

    # Losing the lease means no transcript read and no evaluation.
    store = SimpleNamespace(get=AsyncMock())
    result = asyncio.run(
        VivaFeedbackService(repository, store, evaluator).generate(session.id, "owner")
    )

    assert result == {"status": "pending", "feedback": None}
    store.get.assert_not_awaited()
    assert evaluator.inputs == []


def test_a_failed_evaluation_clears_the_lease_and_asking_again_retries(
    repository, caplog
):
    session = saved(repository, concluded())

    async def fail():
        raise EvaluationFailed("private transcript words", kind="provider", status=503)

    caplog.set_level(logging.ERROR)
    with pytest.raises(FeedbackFailed):
        asyncio.run(
            feedback_service(repository, FakeEvaluator(fail)).generate(
                session.id, "owner"
            )
        )

    stored = reload(repository, session)
    # Nothing is stored for a failure: no feedback, and the lease is released.
    assert stored.feedback is None
    assert stored.feedback_lease_until is None
    assert "event=viva_feedback_failed" in caplog.text
    assert "error_type=EvaluationFailed" in caplog.text
    # Whether the provider or grounding failed, and the provider's status,
    # without the message.
    assert "kind=provider status=503" in caplog.text
    assert "private transcript words" not in caplog.text

    retried = asyncio.run(
        feedback_service(repository, FakeEvaluator()).generate(session.id, "owner")
    )
    assert retried == {"status": "ready", "feedback": REPORT}


def test_an_evaluation_past_the_deadline_fails(repository, monkeypatch):
    monkeypatch.setattr(viva_feedback_service, "EVALUATION_DEADLINE_SECONDS", 0.01)
    session = saved(repository, concluded())

    async def slow():
        await asyncio.sleep(1)

    with pytest.raises(FeedbackFailed):
        asyncio.run(
            feedback_service(repository, FakeEvaluator(slow)).generate(
                session.id, "owner"
            )
        )

    assert reload(repository, session).feedback_lease_until is None


@pytest.mark.parametrize(
    ("changes", "transcript"),
    [
        ({}, None),
        ({"status": "in_progress"}, TRANSCRIPT),
        ({"status": "abandoned"}, TRANSCRIPT),
    ],
)
def test_no_feedback_without_a_concluded_transcript(repository, changes, transcript):
    session = saved(repository, concluded(**changes), transcript)
    evaluator = FakeEvaluator()

    with pytest.raises(FeedbackUnavailable):
        asyncio.run(
            feedback_service(repository, evaluator).generate(session.id, "owner")
        )
    assert evaluator.inputs == []


def test_a_rename_during_evaluation_keeps_both_the_title_and_the_report(repository):
    session = saved(repository, concluded())

    async def rename():
        current = await repository.get_session_for_user("owner", session.id)
        current.title = "Renamed while writing"
        await repository.update_session(current)

    result = asyncio.run(
        feedback_service(repository, FakeEvaluator(rename)).generate(
            session.id, "owner"
        )
    )

    assert result["status"] == "ready"
    stored = reload(repository, session)
    assert stored.title == "Renamed while writing"
    assert stored.feedback == REPORT
    assert stored.feedback_lease_until is None


def test_a_writer_whose_lease_was_taken_over_does_not_overwrite(repository, caplog):
    """A stalled writer must not clobber the request that took over its lease."""
    session = saved(repository, concluded())
    newer = utc_now() + datetime.timedelta(seconds=40)

    async def stall_then_lose_the_lease():
        current = await repository.get_session_for_user("owner", session.id)
        current.feedback_lease_until = newer
        await repository.update_session(current)

    caplog.set_level(logging.WARNING)
    result = asyncio.run(
        feedback_service(repository, FakeEvaluator(stall_then_lose_the_lease)).generate(
            session.id, "owner"
        )
    )

    stored = reload(repository, session)
    # The newer writer's lease stands; this writer's result is dropped.
    assert stored.feedback is None
    assert stored.feedback_lease_until == newer
    assert result == {"status": "pending", "feedback": None}
    assert "event=viva_feedback_lease_lost" in caplog.text


def test_a_set_viva_passes_its_report_on_and_asking_again_retries_that(repository):
    assignment = AssignmentRef(group_id="g1", assignment_id="a1")
    session = saved(repository, concluded(assignment=assignment))
    results = SimpleNamespace(
        record=AsyncMock(side_effect=[RuntimeError("down"), None])
    )
    service = feedback_service(repository, FakeEvaluator(), results)

    # The student's report survives a failure to pass it on.
    assert asyncio.run(service.generate(session.id, "owner"))["status"] == ("ready")
    assert asyncio.run(service.generate(session.id, "owner"))["feedback"] == REPORT
    assert results.record.await_count == 2
    assert results.record.await_args.args[0].feedback == REPORT


def test_a_viva_not_set_by_anyone_passes_nothing_on(repository):
    session = saved(repository, concluded())
    results = SimpleNamespace(record=AsyncMock())

    asyncio.run(
        feedback_service(repository, FakeEvaluator(), results).generate(
            session.id, "owner"
        )
    )

    results.record.assert_not_awaited()


def test_the_agent_reads_the_scope_the_student_chose():
    selection = CurriculumSelection(
        class_level=7,
        subject_id="science",
        subject_name="Science",
        chapters=[
            {
                "id": "nutrition-in-plants",
                "name": "Nutrition in Plants",
                "topics": [
                    {"id": "photosynthesis", "name": "Photosynthesis"},
                    {"id": "custom-topic-1", "name": "Hydroponics"},
                ],
            }
        ],
    )
    data = evaluation_input(
        concluded(curriculum_selection=selection, board="ICSE"), TRANSCRIPT
    )

    assert data.class_level == 7
    assert data.board == "ICSE"
    assert data.subject == "Science"
    assert data.chapter == "Nutrition in Plants"
    assert data.topics == ["Photosynthesis"]
    assert data.custom_topics == ["Hydroponics"]
    assert data.student_name == "Riya Sharma"
    assert data.topic == "Nutrition in Plants: Photosynthesis"


def test_a_free_text_viva_has_only_its_topic_as_scope():
    data = evaluation_input(concluded(), TRANSCRIPT)

    assert data.subject is None and data.chapter is None and data.board is None
    assert data.topics == [] and data.custom_topics == []


def test_the_feedback_endpoint_maps_outcomes_to_http():
    generate = AsyncMock(return_value={"status": "ready", "feedback": REPORT})
    app.dependency_overrides[get_viva_feedback_service] = lambda: SimpleNamespace(
        generate=generate
    )
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner"
    )
    session_id = new_session_id(utc_now())
    try:
        client = TestClient(app)
        response = client.post(f"/api/v1/viva/{session_id}/feedback")
        assert response.status_code == 200
        assert response.json()["status"] == "ready"
        assert response.json()["feedback"]["next_goal"] == REPORT.next_goal
        assert "score" not in response.text
        generate.assert_awaited_once_with(session_id, "owner")

        generate.side_effect = FeedbackFailed()
        failed = client.post(f"/api/v1/viva/{session_id}/feedback")
        assert failed.status_code == 503
        assert failed.headers["retry-after"] == "2"
        generate.side_effect = FeedbackUnavailable()
        assert client.post(f"/api/v1/viva/{session_id}/feedback").status_code == 409
        assert client.post("/api/v1/viva/not-an-id/feedback").status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_the_agent_reads_every_chapter_of_a_wider_viva():
    selection = CurriculumSelection(
        class_level=11,
        subject_id="mathematics",
        subject_name="Mathematics",
        chapters=[
            {
                "id": "ch-01-sets",
                "name": "Sets",
                "topics": [{"id": "venn-diagrams", "name": "Venn diagrams"}],
            },
            {
                "id": "ch-02-relations-and-functions",
                "name": "Relations and Functions",
                "topics": [{"id": "types-of-relations", "name": "Types of relations"}],
            },
        ],
    )
    data = evaluation_input(concluded(curriculum_selection=selection), TRANSCRIPT)

    assert data.chapter == "Sets, Relations and Functions"
    assert data.topics == ["Venn diagrams", "Types of relations"]
    assert data.custom_topics == []
