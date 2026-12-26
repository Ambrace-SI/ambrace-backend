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
from app.db.session_repository import (
    RepositoryUnavailable,
    SessionConflict,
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


def feedback_service(
    repository, evaluator, results=None, memory=None
) -> VivaFeedbackService:
    return VivaFeedbackService(
        repository, transcripts(repository), evaluator, results, memory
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
    service = feedback_service(repository, evaluator, memory=memory)
    return asyncio.run(service.generate(session.id, "owner"))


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
