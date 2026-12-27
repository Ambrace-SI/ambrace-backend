"""Feedback is started by the request and written by the worker, once, behind a lease."""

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
from app.db.account_repository import AccountRepository
from app.db.models import AssignmentRef, VivaSession, new_session_id, utc_now
from app.db.session_repository import (
    RepositoryUnavailable,
    SessionConflict,
    SessionNotFound,
    SessionRepository,
)
from app.db.transcript_repository import TranscriptRepository
from app.domain.curriculum import CurriculumSelection
from app.domain.learning import (
    ChapterLearning,
    ChapterRef,
    ConceptLearning,
    LearningEvidence,
    Observation,
)
from app.evaluation.contracts import (
    ConceptFinding,
    EvaluationInput,
    KnownConcept,
    StageCounts,
    Transcript,
    VivaReport,
)
from app.evaluation.ports import EvaluationFailed
from app.interfaces.report_starter import ReportStartFailed
from app.main import app
from app.services import viva_feedback_service
from app.services.viva_feedback_service import (
    QUEUED_LEASE,
    RUN_LEASE,
    FeedbackFailed,
    FeedbackUnavailable,
    VivaFeedbackService,
    evaluation_input,
    feedback_status,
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
    """Returns its report, running `behaviour` first, and records what it was given."""

    id = "fake-model:prompt-v4"

    def __init__(self, behaviour=None, report=None):
        self.behaviour = behaviour
        self.report = report or REPORT
        self.inputs: list[EvaluationInput] = []

    async def evaluate(self, data: EvaluationInput) -> VivaReport:
        self.inputs.append(data)
        if self.behaviour is not None:
            await self.behaviour()
        return self.report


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


class FakeStarter:
    """Records what it was asked to start; `fail` makes it raise instead."""

    def __init__(self):
        self.calls: list[tuple[str, str, datetime.datetime]] = []
        self.fail = False

    async def start(self, user_id, session_id, lease):
        if self.fail:
            raise ReportStartFailed("private words")
        self.calls.append((user_id, session_id, lease))


def feedback_service(
    repository, evaluator, results=None, memory=None
) -> VivaFeedbackService:
    return VivaFeedbackService(
        repository,
        transcripts(repository),
        evaluator,
        results,
        memory,
        starter=FakeStarter(),
        accounts=AccountRepository(repository.client, repository.table_name),
    )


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


def ask(service, session: VivaSession) -> dict:
    return asyncio.run(service.generate(session.id, "owner"))


def work(service, session: VivaSession, call: int = -1) -> None:
    """Run the worker for a start the service asked for, the latest by default."""
    user_id, session_id, lease = service.starter.calls[call]
    asyncio.run(service.write(session_id, user_id, lease))


def written(service, session: VivaSession) -> dict:
    """Ask, let the worker run if one was started, and return what is stored.

    The stored state, not a further call: a "ready" call also passes the result
    on and remembers it, which would count twice in the tests that count those.
    """
    started = len(service.starter.calls)
    result = ask(service, session)
    if len(service.starter.calls) == started:
        return result
    work(service, session)
    stored = reload(service.repository, session)
    return {"status": feedback_status(stored), "feedback": stored.feedback}


def test_a_session_stores_and_reloads_feedback_failed_at(repository):
    failed_at = datetime.datetime(2026, 3, 4, 5, 6, 7, 123457, tzinfo=datetime.UTC)
    session = saved(repository, concluded(feedback_failed_at=failed_at))

    assert reload(repository, session).feedback_failed_at == failed_at


def test_the_first_call_starts_the_worker_and_answers_pending(repository):
    session = saved(repository, concluded())
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)
    before = utc_now()

    result = ask(service, session)

    assert result == {"status": "pending", "feedback": None}
    stored = reload(repository, session)
    assert service.starter.calls == [("owner", session.id, stored.feedback_lease_until)]
    queued_for = stored.feedback_lease_until - before
    assert QUEUED_LEASE <= queued_for < QUEUED_LEASE + datetime.timedelta(seconds=5)
    assert evaluator.inputs == []


def test_a_call_during_a_live_lease_starts_nothing(repository):
    lease = utc_now() + datetime.timedelta(seconds=30)
    session = saved(repository, concluded(feedback_lease_until=lease))
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)

    assert ask(service, session) == {"status": "pending", "feedback": None}
    assert service.starter.calls == []
    assert reload(repository, session).feedback_lease_until == lease
    assert evaluator.inputs == []


def test_write_saves_the_report_and_a_later_call_is_ready(repository):
    memory = FakeMemory()
    session = saved(repository, catalog_session())
    evaluator = FakeEvaluator(report=NEW_CONCEPT)
    service = feedback_service(repository, evaluator, memory=memory)

    assert ask(service, session)["status"] == "pending"
    work(service, session)

    assert len(memory.recorded) == 1
    stored = reload(repository, session)
    assert stored.feedback_lease_until is None
    assert stored.feedback_failed_at is None
    assert evaluator.inputs[0].transcript == TRANSCRIPT
    assert ask(service, session) == {"status": "ready", "feedback": stored.feedback}
    assert stored.feedback.concepts[0].concept == "Osmosis"
    assert len(service.starter.calls) == 1
    assert len(evaluator.inputs) == 1


def test_the_lease_survives_the_store_round_trip(repository):
    """The worker gets the lease as text in a message, and it must still match."""
    session = saved(repository, concluded())
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)
    ask(service, session)
    [(_, _, sent)] = service.starter.calls
    stored = reload(repository, session).feedback_lease_until
    # Nothing is lost on the way into the table or into the message.
    assert stored == sent
    assert stored.tzinfo is not None
    assert datetime.datetime.fromisoformat(sent.isoformat()) == stored
    asyncio.run(
        service.write(
            session.id, "owner", datetime.datetime.fromisoformat(stored.isoformat())
        )
    )

    assert reload(repository, session).feedback == REPORT


def test_write_with_a_stale_lease_does_nothing(repository):
    session = saved(repository, concluded())
    seen = []

    async def deliver_the_same_start_again():
        # The claim has replaced the queued lease, so this one stops.
        await service.write(session.id, "owner", service.starter.calls[0][2])
        seen.append(await repository.get_session_for_user("owner", session.id))

    evaluator = FakeEvaluator(deliver_the_same_start_again)
    service = feedback_service(repository, evaluator)
    ask(service, session)
    work(service, session)
    # And once more after the report is saved.
    work(service, session)

    assert len(evaluator.inputs) == 1
    queued = service.starter.calls[0][2]
    run_for = seen[0].feedback_lease_until - queued
    assert run_for > RUN_LEASE - QUEUED_LEASE - datetime.timedelta(seconds=5)
    assert reload(repository, session).feedback == REPORT


def test_write_marks_a_failed_evaluation_and_the_next_call_answers_503_once(
    repository, caplog
):
    session = saved(repository, concluded())

    async def fail():
        raise EvaluationFailed("private transcript words", kind="provider", status=503)

    evaluator = FakeEvaluator(fail)
    service = feedback_service(repository, evaluator)
    caplog.set_level(logging.ERROR)
    ask(service, session)
    before = utc_now()
    work(service, session)

    stored = reload(repository, session)
    assert stored.feedback is None
    assert stored.feedback_lease_until is None
    assert before <= stored.feedback_failed_at <= utc_now()
    assert "event=viva_feedback_failed" in caplog.text
    assert "error_type=EvaluationFailed" in caplog.text
    # Whether the provider or grounding failed, and the provider's status,
    # without the message.
    assert "kind=provider status=503" in caplog.text
    assert "private transcript words" not in caplog.text

    with pytest.raises(FeedbackFailed):
        ask(service, session)
    assert reload(repository, session).feedback_failed_at is None
    assert len(service.starter.calls) == 1

    # "Try again": the next call starts a new run.
    evaluator.behaviour = None
    assert ask(service, session) == {"status": "pending", "feedback": None}
    assert len(service.starter.calls) == 2
    work(service, session)
    assert ask(service, session) == {"status": "ready", "feedback": REPORT}


def test_two_calls_after_a_failure_both_answer_503():
    """The second poll loses the write that clears the mark. A conflict would
    reach the client as 409, "no transcript", which has no retry."""
    session = concluded(feedback_failed_at=utc_now())
    repository = SimpleNamespace(
        get_session_for_user=AsyncMock(return_value=session),
        update_session=AsyncMock(side_effect=SessionConflict()),
    )
    starter = FakeStarter()
    service = VivaFeedbackService(
        repository, SimpleNamespace(get=AsyncMock()), FakeEvaluator(), starter=starter
    )

    with pytest.raises(FeedbackFailed):
        asyncio.run(service.generate(session.id, "owner"))

    repository.update_session.assert_awaited_once()
    assert starter.calls == []


def test_an_old_failure_mark_starts_a_fresh_run(repository):
    failed_at = utc_now() - datetime.timedelta(seconds=151)
    session = saved(repository, concluded(feedback_failed_at=failed_at))
    service = feedback_service(repository, FakeEvaluator())

    assert ask(service, session) == {"status": "pending", "feedback": None}

    assert len(service.starter.calls) == 1
    assert reload(repository, session).feedback_failed_at is None


def test_no_transcript_answers_409_and_starts_nothing(repository):
    session = saved(repository, concluded(), transcript=None)
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)

    with pytest.raises(FeedbackUnavailable):
        ask(service, session)

    assert service.starter.calls == []
    assert reload(repository, session).feedback_lease_until is None
    assert evaluator.inputs == []


def test_write_without_a_transcript_releases_the_lease_and_leaves_no_failure_mark(
    repository,
):
    session = saved(repository, concluded())
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)
    ask(service, session)
    asyncio.run(transcripts(repository).delete("owner", session.id))

    work(service, session)

    stored = reload(repository, session)
    assert stored.feedback_lease_until is None
    assert stored.feedback_failed_at is None
    assert evaluator.inputs == []
    with pytest.raises(FeedbackUnavailable):
        ask(service, session)


def test_a_start_that_fails_releases_the_lease_and_answers_503(repository, caplog):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    service.starter.fail = True

    with pytest.raises(FeedbackFailed):
        ask(service, session)

    stored = reload(repository, session)
    assert stored.feedback_lease_until is None
    assert stored.feedback_failed_at is None
    assert "event=viva_feedback_start_failed error_type=ReportStartFailed" in (
        caplog.text
    )
    assert "private words" not in caplog.text
    # Nothing to wait for: asking again starts at once.
    service.starter.fail = False
    assert ask(service, session)["status"] == "pending"


def test_a_start_that_fails_never_surfaces_a_conflict_from_the_release():
    session = concluded()
    repository = SimpleNamespace(
        get_session_for_user=AsyncMock(return_value=session),
        update_session=AsyncMock(side_effect=[None, SessionConflict()]),
    )
    repository.get_session_for_user.side_effect = [session, SessionNotFound()]
    starter = FakeStarter()
    starter.fail = True
    store = SimpleNamespace(get=AsyncMock(return_value=TRANSCRIPT))

    with pytest.raises(FeedbackFailed):
        asyncio.run(
            VivaFeedbackService(
                repository, store, FakeEvaluator(), starter=starter
            ).generate(session.id, "owner")
        )


def test_without_a_starter_nothing_is_left_queued(repository):
    session = saved(repository, concluded())
    service = VivaFeedbackService(repository, transcripts(repository), FakeEvaluator())

    with pytest.raises(FeedbackFailed):
        ask(service, session)

    assert reload(repository, session).feedback_lease_until is None


def test_write_after_the_viva_is_deleted_returns_and_remembers_nothing(
    repository, caplog
):
    memory = FakeMemory()
    session = saved(repository, catalog_session())

    async def delete_the_viva():
        current = await repository.get_session_for_user("owner", session.id)
        await repository.delete_session(current)

    evaluator = FakeEvaluator(delete_the_viva, NEW_CONCEPT)
    service = feedback_service(repository, evaluator, memory=memory)
    ask(service, session)

    work(service, session)

    assert len(evaluator.inputs) == 1
    assert memory.recorded == []
    assert "event=viva_feedback_write_stopped error_type=SessionNotFound" in (
        caplog.text
    )
    with pytest.raises(SessionNotFound):
        reload(repository, session)
    # A start that arrives after the deletion stops too.
    work(service, session)


def test_write_never_raises(repository, caplog):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    service.transcripts = SimpleNamespace(
        get=AsyncMock(side_effect=RepositoryUnavailable("private words"))
    )

    work(service, session)

    assert "event=viva_feedback_write_stopped error_type=RepositoryUnavailable" in (
        caplog.text
    )
    assert "private words" not in caplog.text


def test_an_expired_run_lease_lets_the_next_call_start_again(repository):
    """The worker crashed or timed out: nothing was saved and no mark was left."""
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    crashed = reload(repository, session)
    crashed.feedback_lease_until = utc_now() - datetime.timedelta(seconds=1)
    asyncio.run(repository.update_session(crashed))

    assert ask(service, session) == {"status": "pending", "feedback": None}

    assert len(service.starter.calls) == 2
    # The crashed run's start, delivered again, is not the one that writes.
    work(service, session, call=0)
    assert reload(repository, session).feedback is None
    work(service, session)
    assert ask(service, session) == {"status": "ready", "feedback": REPORT}


def test_the_report_is_written_saved_and_returned(repository):
    session = saved(repository, concluded())
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)

    result = written(service, session)

    assert result == {"status": "ready", "feedback": REPORT}
    stored = reload(repository, session)
    assert stored.feedback == REPORT
    assert stored.feedback_lease_until is None
    assert evaluator.inputs[0].transcript == TRANSCRIPT


def test_asking_again_returns_the_saved_report_without_evaluating(repository):
    session = saved(repository, concluded())
    evaluator = FakeEvaluator()
    service = feedback_service(repository, evaluator)
    first = written(service, session)

    assert ask(service, session) == first
    assert len(evaluator.inputs) == 1


def test_another_live_lease_means_pending_and_no_second_evaluation(repository):
    lease = utc_now() + datetime.timedelta(seconds=30)
    session = saved(repository, concluded(feedback_lease_until=lease))
    evaluator = FakeEvaluator()

    # A live lease means no transcript read and no evaluation.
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

    result = written(feedback_service(repository, FakeEvaluator()), session)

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
    starter = FakeStarter()

    # Losing the lease means no start and no evaluation.
    store = SimpleNamespace(get=AsyncMock(return_value=TRANSCRIPT))
    result = asyncio.run(
        VivaFeedbackService(repository, store, evaluator, starter=starter).generate(
            session.id, "owner"
        )
    )

    assert result == {"status": "pending", "feedback": None}
    assert starter.calls == []
    assert evaluator.inputs == []


def test_an_evaluation_past_the_deadline_fails(repository, monkeypatch):
    monkeypatch.setattr(viva_feedback_service, "EVALUATION_DEADLINE_SECONDS", 0.01)
    session = saved(repository, concluded())

    async def slow():
        await asyncio.sleep(1)

    service = feedback_service(repository, FakeEvaluator(slow))
    ask(service, session)
    work(service, session)

    assert reload(repository, session).feedback_lease_until is None
    with pytest.raises(FeedbackFailed):
        ask(service, session)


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
    service = feedback_service(repository, evaluator)

    with pytest.raises(FeedbackUnavailable):
        ask(service, session)
    assert service.starter.calls == []
    assert evaluator.inputs == []


def test_a_rename_during_evaluation_keeps_both_the_title_and_the_report(repository):
    session = saved(repository, concluded())

    async def rename():
        current = await repository.get_session_for_user("owner", session.id)
        current.title = "Renamed while writing"
        await repository.update_session(current)

    result = written(feedback_service(repository, FakeEvaluator(rename)), session)

    assert result["status"] == "ready"
    stored = reload(repository, session)
    assert stored.title == "Renamed while writing"
    assert stored.feedback == REPORT
    assert stored.feedback_lease_until is None


def test_a_writer_whose_lease_was_taken_over_does_not_overwrite(repository, caplog):
    """A stalled writer must not clobber the run that took over its lease."""
    session = saved(repository, concluded())
    newer = utc_now() + datetime.timedelta(seconds=40)

    async def stall_then_lose_the_lease():
        current = await repository.get_session_for_user("owner", session.id)
        current.feedback_lease_until = newer
        await repository.update_session(current)

    caplog.set_level(logging.WARNING)
    result = written(
        feedback_service(repository, FakeEvaluator(stall_then_lose_the_lease)),
        session,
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
    assert written(service, session)["status"] == "ready"
    assert ask(service, session)["feedback"] == REPORT
    assert results.record.await_count == 2
    assert results.record.await_args.args[0].feedback == REPORT


def test_a_viva_not_set_by_anyone_passes_nothing_on(repository):
    session = saved(repository, concluded())
    results = SimpleNamespace(record=AsyncMock())

    written(feedback_service(repository, FakeEvaluator(), results), session)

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


# --- Learner memory -----------------------------------------------------------

REF = ChapterRef(
    subject_id="science",
    class_level=7,
    chapter_id="ch-03-electricity-circuits-and-their-components",
)
T0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)


class FakeMemory:
    """Holds records by chapter; methods can be made to fail or to hang."""

    def __init__(self, records=None, *, enabled=True, fail_on=(), slow_on=()):
        self.enabled = enabled
        self.records = records or {}
        self.fail_on = set(fail_on)
        self.slow_on = set(slow_on)
        self.recorded: list[LearningEvidence] = []

    async def chapter(self, user_id, chapter):
        if "chapter" in self.slow_on:
            await asyncio.sleep(5)
        if "chapter" in self.fail_on:
            raise RepositoryUnavailable("Osmosis")
        return self.records.get(chapter)

    async def record(self, user_id, evidence):
        assert user_id == "owner"
        if "record" in self.slow_on:
            await asyncio.sleep(5)
        if "record" in self.fail_on:
            raise RepositoryUnavailable("Osmosis")
        self.recorded.append(evidence)


def catalog_session(chapter_id=REF.chapter_id, **changes) -> VivaSession:
    selection = CurriculumSelection(
        class_level=REF.class_level,
        subject_id=REF.subject_id,
        subject_name="Sent by the client",
        chapters=[{"id": chapter_id, "name": "Sent by the client"}],
    )
    return concluded(**({"curriculum_selection": selection} | changes))


def keyed_report(*concepts, **changes) -> VivaReport:
    """A report on (name, stage, key) concepts."""
    findings = [
        ConceptFinding(
            concept=name,
            stage=stage,
            support="independent",
            evidence="e",
            turn_refs=["T2"],
            concept_key=key,
        )
        for name, stage, key in concepts
    ]
    return REPORT.model_copy(
        update={"concepts": findings, "progress": StageCounts.of(findings)} | changes
    )


NEW_CONCEPT = keyed_report(("Osmosis", "building", None))


def record_with(key, stage, at, name="Osmosis") -> ChapterLearning:
    observation = Observation(
        source="viva", source_id="earlier", at=at, stage=stage, support="independent"
    )
    return ChapterLearning(
        class_level=REF.class_level,
        subject_id=REF.subject_id,
        subject_name="Science",
        chapter_id=REF.chapter_id,
        chapter_name="Electricity",
        updated_at=at,
        concepts={key: ConceptLearning(key=key, name=name, history=[observation])},
    )


def generate(repository, session, evaluator, memory):
    """What the student gets: the stored report once a started worker has run."""
    return written(feedback_service(repository, evaluator, memory=memory), session)


def test_a_new_concept_is_given_a_key_and_remembered(repository):
    memory = FakeMemory()
    session = saved(repository, catalog_session())

    result = generate(repository, session, FakeEvaluator(report=NEW_CONCEPT), memory)

    assert result["feedback"].concepts[0].concept_key == "c-osmosis"
    assert result["feedback"].previous_stages == {}
    assert reload(repository, session).feedback == result["feedback"]
    [evidence] = memory.recorded
    assert [f.concept_key for f in evidence.findings] == ["c-osmosis"]
    assert (evidence.source, evidence.source_id) == ("viva", session.id)
    assert evidence.chapter == REF
    # The catalog's names, not the client's.
    assert evidence.subject_name == "Science"
    assert evidence.chapter_name == "Electricity: Circuits and their Components"


def test_the_report_shows_the_stage_the_concept_moved_from(repository):
    memory = FakeMemory({REF: record_with("c-osmosis", "starting", T0)})
    evaluator = FakeEvaluator(report=keyed_report(("Osmosis", "secure", "c-osmosis")))
    session = saved(repository, catalog_session())

    result = generate(repository, session, evaluator, memory)

    assert result["feedback"].previous_stages == {"c-osmosis": "starting"}
    assert evaluator.inputs[0].known_concepts == [
        KnownConcept(key="c-osmosis", name="Osmosis")
    ]


def test_the_evaluator_is_told_names_never_stages(repository):
    memory = FakeMemory({REF: record_with("c-osmosis", "starting", T0)})
    evaluator = FakeEvaluator(report=NEW_CONCEPT)

    generate(repository, saved(repository, catalog_session()), evaluator, memory)

    told = evaluator.inputs[0].model_dump_json(include={"known_concepts"})
    assert "Osmosis" in told
    assert "starting" not in told


@pytest.mark.parametrize("failing", ["chapter", "record"])
def test_a_memory_failure_never_costs_the_student_their_report(repository, failing):
    memory = FakeMemory(fail_on={failing})
    session = saved(repository, catalog_session())

    result = generate(repository, session, FakeEvaluator(report=NEW_CONCEPT), memory)

    assert result["status"] == "ready"
    stored = reload(repository, session)
    assert stored.feedback == result["feedback"]
    assert stored.feedback_lease_until is None


def test_a_failure_to_apply_memory_never_costs_the_student_their_report(
    repository, monkeypatch, caplog
):
    def fail(*args):
        raise ValueError("Osmosis")

    monkeypatch.setattr(viva_feedback_service, "resolve_keys", fail)
    memory = FakeMemory()
    session = saved(repository, catalog_session())
    evaluator = FakeEvaluator(report=keyed_report(("Osmosis", "building", "c-made-up")))

    result = generate(repository, session, evaluator, memory)

    assert result["status"] == "ready"
    assert result["feedback"].concepts[0].concept_key is None
    assert memory.recorded == []
    assert "event=learner_memory_apply_failed error_type=ValueError" in caplog.text
    assert "Osmosis" not in caplog.text


def test_asking_again_remembers_a_keyed_report_that_was_missed(repository):
    memory = FakeMemory(fail_on={"record"})
    evaluator = FakeEvaluator(report=NEW_CONCEPT)
    session = saved(repository, catalog_session())
    generate(repository, session, evaluator, memory)
    assert memory.recorded == []

    memory.fail_on.clear()
    generate(repository, session, evaluator, memory)

    assert len(memory.recorded) == 1
    assert len(evaluator.inputs) == 1


def test_asking_again_for_a_report_written_before_memory_records_nothing(repository):
    memory = FakeMemory()
    session = saved(repository, catalog_session(feedback=NEW_CONCEPT))

    result = generate(repository, session, FakeEvaluator(), memory)

    assert result["feedback"] == NEW_CONCEPT
    assert memory.recorded == []


def test_a_remembered_concept_that_was_not_tested_is_left_out_of_the_report(
    repository,
):
    memory = FakeMemory({REF: record_with("c-osmosis", "starting", T0)})
    report = keyed_report(
        ("Osmosis", None, "c-osmosis"),
        ("Diffusion", "secure", None),
        ("Turgor", None, None),
    )
    session = saved(repository, catalog_session())

    result = generate(repository, session, FakeEvaluator(report=report), memory)

    kept = [(c.concept, c.concept_key) for c in result["feedback"].concepts]
    assert kept == [("Diffusion", "c-diffusion"), ("Turgor", None)]
    assert result["feedback"].progress == report.progress
    assert result["feedback"].previous_stages == {}
    assert [f.concept_key for f in memory.recorded[0].findings] == ["c-diffusion"]


def test_an_invented_key_is_replaced(repository):
    memory = FakeMemory({REF: record_with("c-diffusion", "secure", T0, "Diffusion")})
    evaluator = FakeEvaluator(report=keyed_report(("Osmosis", "building", "c-made-up")))
    session = saved(repository, catalog_session())

    result = generate(repository, session, evaluator, memory)

    assert result["feedback"].concepts[0].concept_key == "c-osmosis"


def test_a_typed_topic_viva_is_not_remembered(repository, caplog):
    memory = FakeMemory()
    session = saved(repository, concluded())
    evaluator = FakeEvaluator(report=keyed_report(("Osmosis", "building", "c-made-up")))

    generate(repository, session, evaluator, memory)

    assert memory.recorded == []
    stored = reload(repository, session).feedback
    assert stored.concepts[0].concept_key is None
    assert stored.previous_stages is None
    assert "learner_memory_record_failed" not in caplog.text


def test_a_chapter_the_catalog_lacks_is_not_remembered(repository):
    memory = FakeMemory()
    session = saved(repository, catalog_session(chapter_id="motion"))
    evaluator = FakeEvaluator(report=keyed_report(("Osmosis", "building", "c-made-up")))

    generate(repository, session, evaluator, memory)

    stored = reload(repository, session).feedback
    assert stored.concepts[0].concept_key is None
    assert stored.previous_stages is None
    assert memory.recorded == []


@pytest.mark.parametrize(
    "memory",
    [FakeMemory(enabled=False), FakeMemory(fail_on={"chapter"}), None],
    ids=["switched off", "read failed", "no table"],
)
def test_a_key_the_model_wrote_is_cleared_when_memory_was_not_recalled(
    repository, memory
):
    evaluator = FakeEvaluator(report=keyed_report(("Osmosis", "building", "c-made-up")))
    session = saved(repository, catalog_session())

    generate(repository, session, evaluator, memory)

    stored = reload(repository, session).feedback
    assert stored.concepts[0].concept_key is None
    assert stored.previous_stages is None
    assert evaluator.inputs[0].known_concepts == []
    if memory is not None:
        assert memory.recorded == []


def test_a_writer_that_lost_its_lease_remembers_nothing_it_did_not_save(repository):
    memory = FakeMemory()
    session = saved(repository, catalog_session())

    async def stall_then_lose_the_lease():
        current = await repository.get_session_for_user("owner", session.id)
        current.feedback_lease_until = utc_now() + datetime.timedelta(seconds=40)
        await repository.update_session(current)

    evaluator = FakeEvaluator(stall_then_lose_the_lease, NEW_CONCEPT)
    result = generate(repository, session, evaluator, memory)

    assert result == {"status": "pending", "feedback": None}
    assert memory.recorded == []


def test_without_a_memory_the_service_behaves_as_before(repository):
    session = saved(repository, catalog_session())
    evaluator = FakeEvaluator(report=NEW_CONCEPT)

    result = generate(repository, session, evaluator, None)

    assert result == {"status": "ready", "feedback": NEW_CONCEPT}
    assert generate(repository, session, evaluator, None) == result
    assert len(evaluator.inputs) == 1


def test_a_report_with_too_little_evidence_is_not_remembered(repository):
    memory = FakeMemory()
    report = keyed_report(
        ("Osmosis", "building", None), evidence_status="insufficient_evidence"
    )

    generate(
        repository,
        saved(repository, catalog_session()),
        FakeEvaluator(report=report),
        memory,
    )

    assert memory.recorded == []


@pytest.mark.parametrize("ended", [True, False])
def test_a_viva_with_no_end_time_is_dated_by_its_start(repository, ended):
    memory = FakeMemory()
    started_at = T0 + datetime.timedelta(days=1)
    ended_at = started_at + datetime.timedelta(minutes=5) if ended else None
    session = saved(
        repository, catalog_session(started_at=started_at, ended_at=ended_at)
    )

    generate(repository, session, FakeEvaluator(report=NEW_CONCEPT), memory)

    assert memory.recorded[0].at == (ended_at or started_at)


@pytest.mark.parametrize(
    ("failing", "event"),
    [
        ("record", "learner_memory_record_failed"),
        ("chapter", "learner_memory_read_failed"),
    ],
)
def test_throttled_memory_is_one_log_line_and_no_text(
    repository, caplog, failing, event
):
    session = saved(repository, catalog_session())

    generate(
        repository,
        session,
        FakeEvaluator(report=NEW_CONCEPT),
        FakeMemory(fail_on={failing}),
    )

    assert caplog.text.count("event=learner_memory") == 1
    assert f"event={event} error_type=RepositoryUnavailable" in caplog.text
    assert "Osmosis" not in caplog.text
    assert "c-osmosis" not in caplog.text


def test_a_set_viva_is_remembered_too(repository):
    memory = FakeMemory()
    assignment = AssignmentRef(group_id="g1", assignment_id="a1")
    session = saved(repository, catalog_session(assignment=assignment))

    generate(repository, session, FakeEvaluator(report=NEW_CONCEPT), memory)

    assert len(memory.recorded) == 1


@pytest.mark.parametrize(
    ("name", "returned_key", "key", "previous"),
    [
        ("Osmosis", None, "c-osmosis", {"c-osmosis": "starting"}),
        # Nothing was offered, so a key the model returns means nothing.
        ("Diffusion", "c-osmosis", "c-diffusion", {}),
    ],
)
def test_a_set_viva_is_evaluated_without_memory_and_matched_by_name(
    repository, name, returned_key, key, previous
):
    memory = FakeMemory({REF: record_with("c-osmosis", "starting", T0)})
    evaluator = FakeEvaluator(report=keyed_report((name, "secure", returned_key)))
    assignment = AssignmentRef(group_id="g1", assignment_id="a1")
    session = saved(repository, catalog_session(assignment=assignment))

    result = generate(repository, session, evaluator, memory)

    assert evaluator.inputs[0].known_concepts == []
    assert [c.concept_key for c in result["feedback"].concepts] == [key]
    assert result["feedback"].previous_stages == previous
    [evidence] = memory.recorded
    assert [f.concept_key for f in evidence.findings] == [key]


def test_a_slow_memory_read_does_not_hold_up_the_report(
    repository, monkeypatch, caplog
):
    monkeypatch.setattr(viva_feedback_service, "MEMORY_READ_TIMEOUT_SECONDS", 0.01)
    memory = FakeMemory(slow_on={"chapter"})
    session = saved(repository, catalog_session())

    result = generate(repository, session, FakeEvaluator(report=NEW_CONCEPT), memory)

    assert result == {"status": "ready", "feedback": NEW_CONCEPT}
    assert caplog.text.count("event=learner_memory") == 1
    assert "event=learner_memory_read_failed error_type=TimeoutError" in caplog.text


def test_a_slow_memory_write_does_not_hold_up_the_report_and_is_retried(
    repository, monkeypatch, caplog
):
    monkeypatch.setattr(viva_feedback_service, "MEMORY_WRITE_TIMEOUT_SECONDS", 0.01)
    memory = FakeMemory(slow_on={"record"})
    evaluator = FakeEvaluator(report=NEW_CONCEPT)
    session = saved(repository, catalog_session())

    result = generate(repository, session, evaluator, memory)

    assert result["status"] == "ready"
    assert memory.recorded == []
    assert caplog.text.count("event=learner_memory") == 1
    assert "event=learner_memory_record_failed error_type=TimeoutError" in caplog.text

    memory.slow_on.clear()
    monkeypatch.undo()
    generate(repository, session, evaluator, memory)
    assert len(memory.recorded) == 1


# --- Rate limit on the feedback route -----------------------------------------


@pytest.fixture
def polling():
    """A client whose polls are always answered "pending", with a clean counter.

    The counter lives in process memory, so it is reset on both sides to keep
    these calls out of other tests.
    """
    from app.api.v1.viva import limiter

    limiter.reset()
    app.dependency_overrides[get_viva_feedback_service] = lambda: SimpleNamespace(
        generate=AsyncMock(return_value={"status": "pending", "feedback": None})
    )
    session_id = new_session_id(utc_now())

    def poll(user_id: str) -> int:
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            user_id=user_id
        )
        return TestClient(app).post(f"/api/v1/viva/{session_id}/feedback").status_code

    try:
        yield poll
    finally:
        app.dependency_overrides.pop(get_viva_feedback_service, None)
        app.dependency_overrides.pop(get_current_user, None)
        limiter.reset()


def test_twenty_five_polls_in_a_row_are_never_rate_limited(polling):
    # A client in use today asks every 2 seconds for 50 seconds.
    assert [polling("student-a") for _ in range(25)] == [200] * 25


def test_the_feedback_limit_is_counted_per_user_not_per_address(polling, caplog):
    assert [polling("student-a") for _ in range(90)] == [200] * 90
    with caplog.at_level(logging.WARNING, logger="slowapi"):
        assert polling("student-a") == 429
    # slowapi logs the key it counted by, which here is a user id.
    assert "ratelimit 90 per 1 minute" in caplog.text
    assert "student-a" not in caplog.text
    # A class shares one address: another student there is not cut off.
    assert polling("student-b") == 200


def test_the_limit_key_never_reads_the_token():
    from starlette.requests import Request

    from app.api.v1.viva import _user_or_address

    scope = {
        "type": "http",
        "client": ("203.0.113.9", 4321),
        "headers": [(b"authorization", b"Bearer header.payload.signature")],
    }

    assert _user_or_address(Request(scope)) == "203.0.113.9"

    signed_in = Request(dict(scope))
    signed_in.state.user_id = "student-a"
    assert _user_or_address(signed_in) == "student-a"


# --- The worker: account closure, renames and storage failures -----------------


def close_account(repository) -> None:
    accounts = AccountRepository(repository.client, repository.table_name)
    asyncio.run(accounts.mark_deleted("owner"))


def test_write_for_an_account_closed_after_the_start_never_reaches_the_model(
    repository,
):
    # Account deletion marks the account first and sweeps its vivas afterwards;
    # a queued report must not send the transcript to the model in between.
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    close_account(repository)

    work(service, session)

    assert service.evaluator.inputs == []
    assert reload(repository, session).feedback is None


def test_write_for_an_account_closed_after_the_claim_never_reaches_the_model(
    repository, monkeypatch
):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    read = service.transcripts.get

    async def closed_meanwhile(*args):
        close_account_item = AccountRepository(repository.client, repository.table_name)
        await close_account_item.mark_deleted("owner")
        return await read(*args)

    monkeypatch.setattr(service.transcripts, "get", closed_meanwhile)

    work(service, session)

    stored = reload(repository, session)
    assert service.evaluator.inputs == []
    assert stored.feedback is None
    # Released without a failure mark: nothing is left to retry.
    assert stored.feedback_lease_until is None
    assert stored.feedback_failed_at is None


def test_a_rename_during_the_claim_does_not_abandon_the_report(repository, monkeypatch):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    update = repository.update_session

    async def renamed_first(claiming):
        monkeypatch.setattr(repository, "update_session", update)
        other = await repository.get_session_for_user("owner", session.id)
        other.title = "Renamed"
        await update(other)
        await update(claiming)

    monkeypatch.setattr(repository, "update_session", renamed_first)

    work(service, session)

    stored = reload(repository, session)
    assert stored.title == "Renamed"
    assert stored.feedback == REPORT


def test_a_claim_that_keeps_losing_gives_up_without_calling_the_model(
    repository, monkeypatch
):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    attempts = 0

    async def always_conflicts(claiming):
        nonlocal attempts
        attempts += 1
        raise SessionConflict

    monkeypatch.setattr(repository, "update_session", always_conflicts)

    work(service, session)

    assert attempts == viva_feedback_service.CLAIM_ATTEMPTS
    assert service.evaluator.inputs == []
    # The queued lease is untouched and runs out by itself; nothing failed.
    stored = reload(repository, session)
    assert stored.feedback_lease_until == service.starter.calls[-1][2]
    assert stored.feedback_failed_at is None


def test_a_storage_failure_after_the_claim_leaves_a_failure_mark_not_a_held_lease(
    repository, monkeypatch, caplog
):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)

    async def outage(*args):
        raise RepositoryUnavailable("unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(service.transcripts, "get", outage)
        with caplog.at_level(logging.ERROR):
            work(service, session)

    stored = reload(repository, session)
    assert stored.feedback is None
    assert stored.feedback_lease_until is None
    assert stored.feedback_failed_at is not None
    assert "error_type=RepositoryUnavailable" in caplog.text
    # The student's next call reports the failure, and the one after starts again.
    with pytest.raises(FeedbackFailed):
        ask(service, session)
    assert ask(service, session)["status"] == "pending"


def test_write_never_raises_when_the_failure_cannot_be_recorded_either(
    repository, monkeypatch
):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    update = repository.update_session
    calls = 0

    async def claim_then_outage(target):
        nonlocal calls
        calls += 1
        if calls == 1:
            return await update(target)
        raise RepositoryUnavailable("unavailable")

    async def outage(*args):
        raise RepositoryUnavailable("unavailable")

    monkeypatch.setattr(repository, "update_session", claim_then_outage)
    monkeypatch.setattr(service.transcripts, "get", outage)

    work(service, session)  # must not raise

    # The run lease is the fallback: it stays until it runs out.
    monkeypatch.setattr(repository, "update_session", update)
    stored = reload(repository, session)
    assert stored.feedback is None
    assert stored.feedback_lease_until is not None
    assert stored.feedback_failed_at is None


def test_a_claim_whose_answer_was_lost_is_still_the_workers_own(
    repository, monkeypatch
):
    # The storage client retries a write whose answer was lost; the retry then
    # conflicts with the write that landed.
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    update = repository.update_session

    async def lands_then_conflicts(claiming):
        monkeypatch.setattr(repository, "update_session", update)
        await update(claiming.model_copy())
        raise SessionConflict

    monkeypatch.setattr(repository, "update_session", lands_then_conflicts)

    work(service, session)

    assert reload(repository, session).feedback == REPORT
    assert len(service.evaluator.inputs) == 1


def test_an_account_check_that_fails_before_the_model_call_fails_closed(
    repository, monkeypatch
):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)
    checks = 0

    async def unavailable_second_time(user_id):
        nonlocal checks
        checks += 1
        if checks == 1:
            return False
        raise RepositoryUnavailable("unavailable")

    monkeypatch.setattr(service.accounts, "is_deleted", unavailable_second_time)

    work(service, session)

    stored = reload(repository, session)
    assert service.evaluator.inputs == []
    assert stored.feedback is None
    assert stored.feedback_failed_at is not None


def test_a_failure_after_the_report_is_saved_does_not_erase_it(repository, monkeypatch):
    session = saved(repository, concluded())
    service = feedback_service(repository, FakeEvaluator())
    ask(service, session)

    async def broken(saved_session):
        raise RuntimeError("after the save")

    monkeypatch.setattr(service, "_pass_on_result", broken)

    work(service, session)  # must not raise

    stored = reload(repository, session)
    assert stored.feedback == REPORT
    assert stored.feedback_failed_at is None
