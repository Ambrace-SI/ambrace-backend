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

from app.db.models import VivaSession, new_session_id, utc_now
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
from app.evaluation.contracts import (
    REPORT_SCHEMA_VERSION,
    StageCounts,
    Transcript,
    VivaReport,
)
from app.schemas.viva import VivaStartRequest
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
