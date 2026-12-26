import asyncio
import datetime
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

from app.api.deps import get_viva_feedback_service, get_viva_service
from app.core.config import settings
from app.db.learning_repository import LearningRepository, SourceGone
from app.db.models import AssignmentRef, VivaSession, new_session_id, utc_now
from app.db.profile_repository import UserProfile
from app.db.session_repository import (
    MAX_ITEM_BYTES,
    RepositoryUnavailable,
    SessionConflict,
    SessionNotFound,
    SessionRepository,
    SessionTooLarge,
    session_item,
)
from app.db.transcript_repository import TranscriptRepository
from app.domain.curriculum import CurriculumSelection, SelectedChapter
from app.domain.learning import (
    ChapterLearning,
    ChapterRef,
    EvidenceFinding,
    LearningEvidence,
)
from app.evaluation.contracts import (
    REPORT_SCHEMA_VERSION,
    StageCounts,
    Transcript,
    VivaReport,
)
from app.schemas.viva import VivaStartRequest
from app.services.learner_memory_service import LearnerMemoryService
from app.services.viva_service import VivaService

TRANSCRIPT = Transcript(
    source="gemini-live-v1",
    turns=[
        {"speaker": "examiner", "text": "Why do leaves need light?"},
        {"speaker": "student", "text": "Light gives energy to make food."},
    ],
)
LATE = Transcript(
    source="gemini-live-v1", turns=[{"speaker": "student", "text": "Late words."}]
)


@pytest.fixture
def repository():
    with mock_aws():
        client = boto3.client("dynamodb", region_name="ap-south-1")
        for table_name in ("test-sessions", "test-memory"):
            client.create_table(
                TableName=table_name,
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


def session(owner="owner", created_at=None, **changes):
    now = created_at or utc_now()
    return VivaSession(
        id=new_session_id(now),
        user_id=owner,
        student_name="Student",
        title="Plants",
        topic="Plants",
        class_level="7",
        started_at=now,
        **changes,
    )


def test_create_read_own_session_and_missing_or_foreign_are_inaccessible(repository):
    async def exercise():
        saved = session()
        await repository.create_session(saved)
        assert await repository.get_session_for_user("owner", saved.id) == saved
        for user, identifier in [
            ("other", saved.id),
            ("owner", new_session_id(utc_now())),
            ("owner", "invalid"),
        ]:
            with pytest.raises(SessionNotFound, match="Session not found"):
                await repository.get_session_for_user(user, identifier)
        with pytest.raises(SessionConflict):
            await repository.create_session(saved)

    asyncio.run(exercise())


def test_update_rename_and_delete_use_revision_conditions(repository):
    async def exercise():
        saved = session()
        await repository.create_session(saved)
        stale = await repository.get_session_for_user("owner", saved.id)
        saved.title = "Renamed"
        await repository.update_session(saved)
        current = await repository.get_session_for_user("owner", saved.id)
        assert current.title == "Renamed"
        assert current.revision == 1
        assert current.updated_at >= saved.started_at
        with pytest.raises(SessionConflict):
            await repository.update_session(stale)
        with pytest.raises(SessionConflict):
            await repository.delete_session(stale)
        await repository.delete_session(current)
        with pytest.raises(SessionNotFound):
            await repository.get_session_for_user("owner", saved.id)
        # UpdateItem must not silently recreate a deleted session.
        with pytest.raises(SessionConflict):
            await repository.update_session(current)

    asyncio.run(exercise())


def test_history_order_pagination_and_owner_scope(repository):
    async def exercise():
        base = utc_now()
        saved = [
            session(created_at=base + datetime.timedelta(seconds=i)) for i in range(5)
        ]
        for value in [
            saved[2],
            saved[0],
            saved[4],
            saved[1],
            saved[3],
            session("other"),
        ]:
            await repository.create_session(value)
        first, cursor = await repository.list_sessions_for_user("owner", limit=2)
        second, cursor2 = await repository.list_sessions_for_user(
            "owner", limit=2, cursor=cursor
        )
        third, cursor3 = await repository.list_sessions_for_user(
            "owner", limit=2, cursor=cursor2
        )
        assert [s.id for s in first + second + third] == [s.id for s in reversed(saved)]
        assert cursor3 is None
        assert all(s.user_id == "owner" for s in first + second + third)
        assert await repository.list_sessions_for_user("empty") == ([], None)

    asyncio.run(exercise())


def test_reads_are_strong_and_history_has_one_bounded_query():
    client = MagicMock()
    saved = session()
    client.get_item.return_value = {"Item": session_item(saved)}
    client.query.return_value = {
        "Items": [],
        "LastEvaluatedKey": {
            "pk": {"S": "USER#owner"},
            "sk": {"S": f"SESSION#{saved.id}"},
        },
    }
    repository = SessionRepository(client, "test-sessions")
    asyncio.run(repository.get_session_for_user("owner", saved.id))
    assert client.get_item.call_args.kwargs["ConsistentRead"] is True
    _, cursor = asyncio.run(repository.list_sessions_for_user("owner", cursor=saved.id))
    params = client.query.call_args.kwargs
    assert params["ConsistentRead"] is True
    assert params["ScanIndexForward"] is False
    assert params["Limit"] == 20
    assert params["ExclusiveStartKey"]["pk"] == {"S": "USER#owner"}
    assert "IndexName" not in params
    assert cursor == saved.id
    client.scan.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "private-secret"}},
            "GetItem",
        ),
        ClientError(
            {
                "Error": {
                    "Code": "ProvisionedThroughputExceededException",
                    "Message": "private-secret",
                }
            },
            "GetItem",
        ),
        EndpointConnectionError(endpoint_url="https://private-secret"),
    ],
)
def test_provider_failure_is_sanitized(error):
    client = MagicMock()
    client.get_item.side_effect = error
    with pytest.raises(RepositoryUnavailable) as caught:
        asyncio.run(
            SessionRepository(client, "table").get_session_for_user(
                "owner", session().id
            )
        )
    assert "private-secret" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_the_whole_item_limit_is_checked_before_aws():
    client = MagicMock()
    repository = SessionRepository(client, "table")
    with pytest.raises(SessionTooLarge):
        asyncio.run(
            repository.create_session(
                session().model_copy(update={"topic": "x" * MAX_ITEM_BYTES})
            )
        )
    client.put_item.assert_not_called()


def transcripts(repository) -> TranscriptRepository:
    """Transcript items live in the same table as the sessions."""
    return TranscriptRepository(repository.client, repository.table_name)


def test_a_largest_allowed_hindi_transcript_is_stored_and_read_back(repository):
    # Ten 2,000-character Hindi turns: 60,000 UTF-8 bytes, under the 64 KiB
    # transcript limit, so the item must fit too.
    turns = [{"speaker": "student", "text": "अ" * 2000}] * 10
    big = Transcript.model_validate({"source": "gemini-live-v1", "turns": turns})
    store = transcripts(repository)
    sid = new_session_id(utc_now())

    asyncio.run(store.save("owner", sid, big))

    assert asyncio.run(store.get("owner", sid)) == big


def test_the_first_transcript_for_a_session_is_kept(repository):
    store = transcripts(repository)
    sid = new_session_id(utc_now())

    asyncio.run(store.save("owner", sid, TRANSCRIPT))
    asyncio.run(store.save("owner", sid, LATE))

    assert asyncio.run(store.get("owner", sid)) == TRANSCRIPT


def test_a_transcript_is_only_readable_by_its_owner_and_delete_is_idempotent(
    repository,
):
    store = transcripts(repository)
    sid = new_session_id(utc_now())
    asyncio.run(store.save("owner", sid, TRANSCRIPT))

    assert asyncio.run(store.get("other", sid)) is None
    asyncio.run(store.delete("owner", sid))
    asyncio.run(store.delete("owner", sid))
    assert asyncio.run(store.get("owner", sid)) is None


def test_session_items_stay_small_and_history_never_reads_transcripts(repository):
    async def exercise():
        saved = session()
        await repository.create_session(saved)
        store = transcripts(repository)
        service = VivaService(SimpleNamespace(), repository, transcripts=store)
        await service.conclude_viva_session(saved.id, TRANSCRIPT, "owner")

        raw = repository.client.get_item(
            TableName=repository.table_name,
            Key={"pk": {"S": "USER#owner"}, "sk": {"S": f"SESSION#{saved.id}"}},
        )["Item"]
        assert "Light gives the energy" not in raw["data"]["S"]
        sessions, _ = await repository.list_sessions_for_user("owner")
        assert [s.id for s in sessions] == [saved.id]

    asyncio.run(exercise())


def test_deleting_a_viva_deletes_its_transcript(repository):
    async def exercise():
        saved = session()
        await repository.create_session(saved)
        store = transcripts(repository)
        service = VivaService(SimpleNamespace(), repository, transcripts=store)
        await service.conclude_viva_session(saved.id, TRANSCRIPT, "owner")

        await service.delete_session(saved.id, "owner")

        assert await store.get("owner", saved.id) is None
        with pytest.raises(SessionNotFound):
            await repository.get_session_for_user("owner", saved.id)

    asyncio.run(exercise())


# ------------------------------------------- what memory learned from a viva

REF = ChapterRef(
    subject_id="science", class_level=10, chapter_id="ch-05-life-processes"
)


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def memory_repo(repository):
    return LearningRepository(repository.client, "test-memory", "test-sessions")


@pytest.fixture
def memory(memory_repo):
    return LearnerMemoryService(memory_repo, enabled=True)


def chapter_viva(repository, chapter: ChapterRef = REF) -> VivaSession:
    """A stored viva on that chapter."""
    saved = session(
        curriculum_selection=CurriculumSelection(
            class_level=chapter.class_level,
            subject_id=chapter.subject_id,
            subject_name="Science",
            chapters=[SelectedChapter(id=chapter.chapter_id, name="Life Processes")],
        )
    )
    run(repository.create_session(saved))
    return saved


def evidence_from(viva: VivaSession, chapter: ChapterRef = REF) -> LearningEvidence:
    return LearningEvidence(
        source="viva",
        source_id=viva.id,
        at=viva.started_at,
        chapter=chapter,
        subject_name="Science",
        chapter_name="Life Processes",
        findings=[
            EvidenceFinding(
                concept_key="c-osmosis",
                name="Osmosis",
                stage="building",
                support="independent",
            )
        ],
    )


def deleting(repository, memory) -> VivaService:
    return VivaService(
        SimpleNamespace(),
        repository,
        transcripts=transcripts(repository),
        memory=memory,
    )


def test_deleting_a_viva_removes_what_memory_learned_from_it(repository, memory):
    viva = chapter_viva(repository)
    run(memory.record("owner", evidence_from(viva)))
    assert run(memory.chapter("owner", REF)) is not None

    run(deleting(repository, memory).delete_session(viva.id, "owner"))

    assert run(memory.chapter("owner", REF)) is None


def test_deleting_a_viva_keeps_what_other_vivas_showed(repository, memory):
    first, second = chapter_viva(repository), chapter_viva(repository)
    run(memory.record("owner", evidence_from(first)))
    run(memory.record("owner", evidence_from(second)))

    run(deleting(repository, memory).delete_session(first.id, "owner"))

    record = run(memory.chapter("owner", REF))
    assert [source.source_id for source in record.sources] == [second.id]


def test_deleting_a_viva_forgets_it_even_when_memory_is_switched_off(
    repository, memory, memory_repo
):
    viva = chapter_viva(repository)
    run(memory.record("owner", evidence_from(viva)))
    switched_off = LearnerMemoryService(memory_repo, enabled=False)

    run(deleting(repository, switched_off).delete_session(viva.id, "owner"))

    assert run(memory_repo.get("owner", REF, consistent=True)) is None


def test_a_report_recorded_while_its_viva_is_being_deleted_is_forgotten(
    repository, memory, memory_repo
):
    """It commits after the first forget and before the session goes."""
    viva = chapter_viva(repository)

    class RecordsMeanwhile(TranscriptRepository):
        async def delete(self, user_id, session_id):
            await super().delete(user_id, session_id)
            await memory.record(user_id, evidence_from(viva))

    service = deleting(repository, memory)
    service.transcripts = RecordsMeanwhile(repository.client, repository.table_name)
    run(service.delete_session(viva.id, "owner"))

    assert run(memory_repo.get("owner", REF, consistent=True)) is None


def test_a_report_recorded_after_its_viva_was_deleted_is_refused(
    repository, memory, memory_repo
):
    viva = chapter_viva(repository)
    run(deleting(repository, memory).delete_session(viva.id, "owner"))

    with pytest.raises(SourceGone):
        run(memory.record("owner", evidence_from(viva)))

    assert run(memory_repo.get("owner", REF, consistent=True)) is None


def test_if_forgetting_fails_the_viva_is_not_deleted(repository):
    viva = chapter_viva(repository)
    store = transcripts(repository)
    run(store.save("owner", viva.id, TRANSCRIPT))
    failing = SimpleNamespace(
        forget=AsyncMock(side_effect=RepositoryUnavailable("Memory is unavailable"))
    )

    with pytest.raises(RepositoryUnavailable):
        run(deleting(repository, failing).delete_session(viva.id, "owner"))

    assert run(repository.get_session_for_user("owner", viva.id)) == viva
    assert run(store.get("owner", viva.id)) == TRANSCRIPT


def test_if_only_the_second_forget_fails_the_viva_is_still_deleted(repository, caplog):
    viva = chapter_viva(repository)
    failing = SimpleNamespace(
        forget=AsyncMock(side_effect=[None, RepositoryUnavailable("private-secret")])
    )

    result = run(deleting(repository, failing).delete_session(viva.id, "owner"))

    assert result["status"] == "success"
    with pytest.raises(SessionNotFound):
        run(repository.get_session_for_user("owner", viva.id))
    assert (
        "event=learner_memory_forget_failed error_type=RepositoryUnavailable"
        in caplog.text
    )
    assert "private-secret" not in caplog.text
    assert viva.id not in caplog.text


def test_deleting_a_viva_on_a_chapter_the_catalog_no_longer_knows_still_forgets(
    repository, memory, memory_repo
):
    gone = ChapterRef(subject_id="science", class_level=10, chapter_id="ch-99-retired")
    viva = chapter_viva(repository, gone)
    record = ChapterLearning.model_validate(
        {
            "class_level": gone.class_level,
            "subject_id": gone.subject_id,
            "subject_name": "Science",
            "chapter_id": gone.chapter_id,
            "chapter_name": "Retired",
            "updated_at": viva.started_at,
            "sources": [
                {"source": "viva", "source_id": viva.id, "at": viva.started_at}
            ],
        }
    )
    run(memory_repo.save("owner", record, session_id=viva.id))

    run(deleting(repository, memory).delete_session(viva.id, "owner"))

    assert run(memory_repo.get("owner", gone, consistent=True)) is None


def test_deleting_a_typed_topic_viva_touches_no_memory(repository):
    viva = session()
    run(repository.create_session(viva))
    untouched = SimpleNamespace(forget=AsyncMock())

    run(deleting(repository, untouched).delete_session(viva.id, "owner"))

    untouched.forget.assert_not_awaited()
    with pytest.raises(SessionNotFound):
        run(repository.get_session_for_user("owner", viva.id))


def test_the_viva_service_is_given_memory_even_when_it_is_switched_off(
    repository, monkeypatch
):
    monkeypatch.setattr(settings, "MEMORY_TABLE_NAME", "test-memory")
    monkeypatch.setattr(settings, "LEARNER_MEMORY_ENABLED", False)
    monkeypatch.setattr("app.api.deps.get_repository", lambda: repository)
    monkeypatch.setattr("app.api.deps.init_db", AsyncMock())

    service = run(get_viva_service(SimpleNamespace(), SimpleNamespace()))

    assert isinstance(service.memory, LearnerMemoryService)
    assert service.memory.repository.table_name == "test-memory"


def test_the_feedback_service_is_given_memory_even_when_it_is_switched_off(
    repository, monkeypatch
):
    monkeypatch.setattr(settings, "MEMORY_TABLE_NAME", "test-memory")
    monkeypatch.setattr(settings, "LEARNER_MEMORY_ENABLED", False)
    monkeypatch.setattr("app.api.deps.get_repository", lambda: repository)
    monkeypatch.setattr("app.api.deps.init_db", AsyncMock())

    service = run(get_viva_feedback_service(SimpleNamespace(), SimpleNamespace()))

    assert isinstance(service.memory, LearnerMemoryService)
    assert service.memory.repository.table_name == "test-memory"


def test_service_create_complete_read_history_and_cross_user_writes(repository):
    async def exercise():
        llm = SimpleNamespace(
            create_ephemeral_token=AsyncMock(
                return_value={
                    "token": "ephemeral-private",
                    "model_name": "model",
                    "voice_name": "Kore",
                    "session_duration_minutes": 5,
                }
            )
        )
        store = transcripts(repository)
        service = VivaService(llm, repository, transcripts=store)
        response = await service.start_new_viva_session(
            VivaStartRequest(student_name="Student", topic="Plants", class_level="7"),
            "owner",
        )
        identifier = response["viva_session_id"]
        for operation in [
            service.get_viva_session_details(identifier, "other"),
            service.rename_session(identifier, "Stolen", "other"),
            service.abandon_viva_session(identifier, "other"),
            service.delete_session(identifier, "other"),
            service.conclude_viva_session(identifier, TRANSCRIPT, "other"),
        ]:
            with pytest.raises(SessionNotFound):
                await operation
        await service.rename_session(identifier, "Plant practice", "owner")
        result = await service.conclude_viva_session(identifier, TRANSCRIPT, "owner")
        assert result == {"status": "completed"}
        detail = await service.get_viva_session_details(identifier, "owner")
        assert detail["transcript"] == TRANSCRIPT
        assert detail["feedback"] is None
        assert detail["title"] == "Plant practice"
        assert detail["status"] == "completed"
        # A repeat delivery keeps the first transcript.
        assert await service.conclude_viva_session(identifier, LATE, "owner") == result
        assert await store.get("owner", identifier) == TRANSCRIPT
        assert await service.abandon_viva_session(identifier, "owner") == {
            "status": "completed"
        }
        history = await service.get_user_history("owner")
        assert history["sessions"][0]["viva_session_id"] == identifier
        item = await repository.get_session_for_user("owner", identifier)
        assert "ephemeral-private" not in item.model_dump_json()

    asyncio.run(exercise())


def test_expired_session_cannot_complete_and_history_reconciles(repository):
    async def exercise():
        saved = session(expires_at=utc_now() - datetime.timedelta(seconds=1))
        await repository.create_session(saved)
        store = transcripts(repository)
        service = VivaService(SimpleNamespace(), repository, transcripts=store)
        with pytest.raises(SessionConflict):
            await service.conclude_viva_session(saved.id, LATE, "owner")
        history = await service.get_user_history("owner")
        assert history["sessions"][0]["status"] == "abandoned"
        # Expiry is found before anything is written: no transcript is saved.
        assert await store.get("owner", saved.id) is None

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("board", "expected"),
    [("CBSE", "CBSE"), ("STATE_BOARD", "State board"), ("OTHER", None), (None, None)],
)
def test_the_board_comes_from_the_profile_not_the_client(repository, board, expected):
    async def exercise():
        llm = SimpleNamespace(
            create_ephemeral_token=AsyncMock(
                return_value={
                    "token": "t",
                    "voice_name": "Kore",
                    "session_duration_minutes": 5,
                }
            )
        )
        profiles = SimpleNamespace(
            get=AsyncMock(return_value=UserProfile(name="Riya", board=board))
        )
        service = VivaService(llm, repository, profiles=profiles)
        request = VivaStartRequest(
            student_name="Riya", topic="Plants", class_level="7", board="Forged"
        )
        response = await service.start_new_viva_session(request, "owner")
        minted = llm.create_ephemeral_token.await_args.args[0]
        assert minted.board == expected
        stored = await repository.get_session_for_user(
            "owner", response["viva_session_id"]
        )
        assert stored.board == expected

    asyncio.run(exercise())


# ------------------------------------------- what memory tells the examiner

ASSIGNMENT = AssignmentRef(group_id="g", assignment_id="a")
FORGED = {"concepts": [{"concept": "Forged"}]}


def chapter_request(chapter_id: str = REF.chapter_id, **changes) -> VivaStartRequest:
    return VivaStartRequest.model_validate(
        {
            "student_name": "Riya",
            "topic": "Life Processes",
            "class_level": str(REF.class_level),
            "curriculum_selection": {
                "class_level": REF.class_level,
                "subject_id": REF.subject_id,
                "subject_name": "Science",
                "chapters": [{"id": chapter_id, "name": "Life Processes"}],
            },
        }
        | changes
    )


def minted_request(repository, memory, request, assignment=None) -> VivaStartRequest:
    """Start a viva and return the request its examiner was built from."""
    llm = SimpleNamespace(
        create_ephemeral_token=AsyncMock(
            return_value={
                "token": "t",
                "voice_name": "Kore",
                "session_duration_minutes": 5,
            }
        )
    )
    service = VivaService(llm, repository, memory=memory)
    started = run(service.start_new_viva_session(request, "owner", assignment))
    # Whatever memory did, the viva started.
    run(repository.get_session_for_user("owner", started["viva_session_id"]))
    return llm.create_ephemeral_token.await_args.args[0]


@pytest.fixture
def remembered(repository, memory):
    """Memory that holds Osmosis for the chapter."""
    run(memory.record("owner", evidence_from(chapter_viva(repository))))
    return memory


@pytest.mark.parametrize(
    "request_",
    [
        chapter_request(),
        VivaStartRequest.model_validate(
            {
                "student_name": "Riya",
                "topic": "Life Processes",
                "class_level": "10",
                "curriculum_scope": {
                    "subject_id": "science",
                    "chapter_id": "ch-05-life-processes",
                },
            }
        ),
    ],
    ids=["curriculum_selection", "curriculum_scope"],
)
def test_a_self_started_viva_on_a_known_chapter_carries_prior_learning(
    repository, remembered, request_
):
    minted = minted_request(repository, remembered, request_)

    assert minted.prior_learning is not None
    assert minted.prior_learning["concepts"][0]["concept"] == "Osmosis"


@pytest.mark.parametrize(
    ("request_", "assignment"),
    [
        (chapter_request(prior_learning=FORGED), None),
        (
            VivaStartRequest(
                student_name="Riya",
                topic="Plants",
                class_level="7",
                prior_learning=FORGED,
            ),
            None,
        ),
        (chapter_request(prior_learning=FORGED), ASSIGNMENT),
    ],
    ids=["known chapter", "typed topic", "set viva"],
)
@pytest.mark.parametrize("has_memory", [True, False])
def test_prior_learning_sent_by_a_client_never_reaches_the_examiner(
    repository, memory, request_, assignment, has_memory
):
    # The client's value parses, so only the server's overwrite removes it.
    assert request_.prior_learning == FORGED

    minted = minted_request(
        repository, memory if has_memory else None, request_, assignment
    )

    assert minted.prior_learning is None


def test_a_set_viva_gets_no_prior_learning(repository, remembered):
    minted = minted_request(repository, remembered, chapter_request(), ASSIGNMENT)

    assert minted.prior_learning is None


def test_a_chapter_the_catalog_lacks_gets_no_prior_learning(repository):
    memory = SimpleNamespace(chapter=AsyncMock())

    minted = minted_request(repository, memory, chapter_request("ch-99-retired"))

    assert minted.prior_learning is None
    memory.chapter.assert_not_awaited()


def test_a_slow_memory_read_does_not_hold_up_the_viva(repository, monkeypatch, caplog):
    monkeypatch.setattr("app.services.viva_service.MEMORY_READ_TIMEOUT_SECONDS", 0.05)

    async def slow(user_id, chapter):
        await asyncio.sleep(5)

    minted = minted_request(
        repository, SimpleNamespace(chapter=slow), chapter_request()
    )

    assert minted.prior_learning is None
    assert "event=learner_memory_read_failed error_type=TimeoutError" in caplog.text


def test_a_failed_memory_read_starts_the_viva_without_it(repository, caplog):
    failing = SimpleNamespace(
        chapter=AsyncMock(side_effect=RepositoryUnavailable("private-secret"))
    )

    minted = minted_request(repository, failing, chapter_request())

    assert minted.prior_learning is None
    assert (
        "event=learner_memory_read_failed error_type=RepositoryUnavailable"
        in caplog.text
    )
    assert "private-secret" not in caplog.text


def test_with_memory_switched_off_there_is_no_prior_learning(
    repository, remembered, memory_repo
):
    switched_off = LearnerMemoryService(memory_repo, enabled=False)

    minted = minted_request(repository, switched_off, chapter_request())

    assert minted.prior_learning is None


# Feedback written before AMBRACE-91, exactly as the old code stored it.
OLD_FEEDBACK = {
    "score": 7,
    "summary": "Explained the cause after a hint.",
    "strong_points": ["Named the raw materials."],
    "areas_of_improvement": ["Why leaves are broad."],
    "next_steps": ["Look at a leaf."],
    "coverage_note": None,
}


def test_an_old_session_loads_with_no_feedback_and_history_still_lists(repository):
    """One old item must not break a page that lists many."""

    async def exercise():
        old = session(status="completed")
        item = session_item(old)
        data = json.loads(item["data"]["S"])
        data |= {"feedback": OLD_FEEDBACK, "transcript": "Teacher: Why?"}
        item["data"]["S"] = json.dumps(data)
        repository.client.put_item(TableName=repository.table_name, Item=item)
        new = session(created_at=utc_now() + datetime.timedelta(seconds=1))
        await repository.create_session(new)

        loaded = await repository.get_session_for_user("owner", old.id)
        assert loaded.feedback is None
        history = await VivaService(SimpleNamespace(), repository).get_user_history(
            "owner"
        )
        assert {s["viva_session_id"] for s in history["sessions"]} == {
            old.id,
            new.id,
        }

    asyncio.run(exercise())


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


def test_a_report_is_stored_with_its_schema_version(repository):
    async def exercise():
        done = session(status="completed", feedback=REPORT)
        await repository.create_session(done)

        item = repository.client.get_item(
            TableName=repository.table_name,
            Key={key: session_item(done)[key] for key in ("pk", "sk")},
        )["Item"]
        stored = json.loads(item["data"]["S"])["feedback"]
        assert stored["schema_version"] == REPORT_SCHEMA_VERSION == 1
        loaded = await repository.get_session_for_user("owner", done.id)
        assert loaded.feedback == REPORT

    asyncio.run(exercise())


def test_a_stored_report_without_a_version_reads_as_version_1():
    stored = REPORT.model_dump(mode="json")
    del stored["schema_version"]

    loaded = VivaSession.model_validate(
        session(status="completed").model_dump() | {"feedback": stored}
    )

    assert loaded.feedback is not None
    assert loaded.feedback.schema_version == 1


def test_a_report_from_a_newer_version_is_hidden_and_logged_without_contents(
    caplog,
):
    stored = REPORT.model_dump(mode="json") | {"schema_version": 2}
    caplog.set_level(logging.WARNING)

    loaded = VivaSession.model_validate(
        session(status="completed").model_dump() | {"feedback": stored}
    )

    assert loaded.feedback is None
    assert "event=viva_feedback_unreadable schema_version=2" in caplog.text
    assert "leaves" not in caplog.text


def test_unreadable_old_feedback_is_logged_without_contents(caplog):
    caplog.set_level(logging.WARNING)

    loaded = VivaSession.model_validate(
        session(status="completed").model_dump() | {"feedback": OLD_FEEDBACK}
    )

    assert loaded.feedback is None
    assert "event=viva_feedback_unreadable schema_version=none" in caplog.text
    assert "raw materials" not in caplog.text
