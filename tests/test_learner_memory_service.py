"""The merge loop around the memory table, and the switch that turns it off."""

import asyncio
import datetime
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

from app.api.deps import get_learner_memory
from app.core.config import settings
from app.db.account_fence import AccountClosed, deleted_account_key
from app.db.learning_repository import (
    LearningConflict,
    LearningRepository,
    SourceGone,
)
from app.db.session_repository import RepositoryUnavailable, SessionRepository
from app.domain.learning import ChapterRef, EvidenceFinding, LearningEvidence
from app.evaluation.contracts import Stage
from app.services.learner_memory_service import LearnerMemoryService

T0 = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
REF = ChapterRef(
    subject_id="science", class_level=10, chapter_id="ch-05-life-processes"
)


@pytest.fixture
def world():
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
        yield SimpleNamespace(
            memory=LearningRepository(client, "test-memory", "test-sessions"),
            sessions=SessionRepository(client, "test-sessions"),
            client=client,
        )
        client.close()


def run(coroutine):
    return asyncio.run(coroutine)


def put_session(world, user_id: str, session_id: str) -> None:
    world.client.put_item(
        TableName="test-sessions",
        Item={"pk": {"S": f"USER#{user_id}"}, "sk": {"S": f"SESSION#{session_id}"}},
    )


def tombstone(world, user_id: str) -> None:
    world.client.put_item(TableName="test-sessions", Item=deleted_account_key(user_id))


def evidence(source_id: str, stage: Stage = "building") -> LearningEvidence:
    return LearningEvidence(
        source="viva",
        source_id=source_id,
        at=T0,
        chapter=REF,
        subject_name="Science",
        chapter_name="Life Processes",
        findings=[
            EvidenceFinding(
                concept_key="c-osmosis",
                name="Osmosis",
                stage=stage,
                support="independent",
            )
        ],
    )


EVIDENCE = evidence("s1")


def stored(world):
    return run(world.memory.get("u1", REF, consistent=True))


def recorded(world, *source_ids: str) -> LearnerMemoryService:
    service = LearnerMemoryService(world.memory, enabled=True)
    for source_id in source_ids:
        put_session(world, "u1", source_id)
        run(service.record("u1", evidence(source_id)))
    return service


class Conflicting(LearningRepository):
    """Refuses the first `failures` writes because another writer got there first.

    Before the first refused save, that other writer really records viva s3.
    """

    def __init__(self, world, failures: int) -> None:
        super().__init__(world.client, "test-memory", "test-sessions")
        self.world = world
        self.failures = failures
        self.writes = 0

    def _collide(self) -> None:
        self.writes += 1
        if self.writes <= self.failures:
            raise LearningConflict

    async def save(self, user_id, record, *, session_id):
        if self.writes == 0 and self.failures:
            put_session(self.world, "u1", "s3")
            other = LearnerMemoryService(self.world.memory, enabled=True)
            await other.record("u1", evidence("s3"))
        self._collide()
        await super().save(user_id, record, session_id=session_id)

    async def delete(self, user_id, record):
        self._collide()
        await super().delete(user_id, record)


class Interleaved(LearningRepository):
    """Runs `between` once, after this writer's read and before its save."""

    def __init__(self, world, between) -> None:
        super().__init__(world.client, "test-memory", "test-sessions")
        self.between = between

    async def get(self, user_id, chapter, *, consistent):
        record = await super().get(user_id, chapter, consistent=consistent)
        if self.between is not None:
            between, self.between = self.between, None
            await between()
        return record


def record_s2_while_s1_is_deleted(world) -> LearnerMemoryService:
    """Viva s2's writer holds a copy with s1 in it while s1 goes and s3 arrives."""
    service = recorded(world, "s1")
    put_session(world, "u1", "s2")
    put_session(world, "u1", "s3")

    async def between():
        await service.forget("u1", "viva", "s1", REF)
        world.client.delete_item(
            TableName="test-sessions",
            Key={"pk": {"S": "USER#u1"}, "sk": {"S": "SESSION#s1"}},
        )
        # The record was deleted with s1, so this creates it again.
        await service.record("u1", evidence("s3"))

    writer = LearnerMemoryService(Interleaved(world, between), enabled=True)
    run(writer.record("u1", evidence("s2")))
    return service


def assert_only_s2_and_s3_are_stored(world) -> None:
    record = stored(world)
    history = record.concepts["c-osmosis"].history
    assert [o.source_id for o in history] == ["s2", "s3"]
    assert [s.source_id for s in record.sources] == ["s2", "s3"]


def test_a_stale_writer_cannot_bring_back_a_deleted_viva(world):
    record_s2_while_s1_is_deleted(world)
    assert_only_s2_and_s3_are_stored(world)


def test_a_stale_writer_before_the_second_forget_does_not_lose_another_viva(world):
    service = record_s2_while_s1_is_deleted(world)
    # A viva deletion forgets again once the session is gone.
    run(service.forget("u1", "viva", "s1", REF))
    assert_only_s2_and_s3_are_stored(world)


def test_recording_twice_writes_once(world):
    put_session(world, "u1", "s1")
    service = LearnerMemoryService(world.memory, enabled=True)
    run(service.record("u1", EVIDENCE))
    first = stored(world).revision
    run(service.record("u1", EVIDENCE))
    assert stored(world).revision == first


def test_a_changed_report_replaces_what_its_viva_said(world):
    service = recorded(world, "s1")
    first = stored(world).revision
    run(service.record("u1", evidence("s1", "secure")))
    record = stored(world)
    assert record.revision != first
    assert [o.stage for o in record.concepts["c-osmosis"].history] == ["secure"]


def test_what_is_recorded_can_be_read(world):
    service = recorded(world, "s1")
    assert run(service.chapter("u1", REF)) == stored(world)
    assert run(service.overview("u1")) == [stored(world)]
    assert run(service.overview("u1", "science")) == [stored(world)]
    assert run(service.overview("u1", "maths")) == []


def test_a_chapter_is_read_eventually_consistently(world, monkeypatch):
    service = recorded(world, "s1")
    get_item = world.client.get_item
    consistent: list[bool] = []

    def spy(**kwargs):
        consistent.append(kwargs["ConsistentRead"])
        return get_item(**kwargs)

    monkeypatch.setattr(world.client, "get_item", spy)
    run(service.chapter("u1", REF))
    run(service.record("u1", EVIDENCE))
    assert consistent == [False, True]


def test_switched_off_nothing_is_written_or_read(world):
    put_session(world, "u1", "s1")
    service = LearnerMemoryService(world.memory, enabled=False)
    run(service.record("u1", EVIDENCE))
    assert stored(world) is None

    recorded(world, "s1")
    assert run(service.chapter("u1", REF)) is None
    assert run(service.overview("u1")) == []


def test_switched_off_forgetting_still_works(world):
    recorded(world, "s1")
    off = LearnerMemoryService(world.memory, enabled=False)
    run(off.forget("u1", "viva", "s1", REF))
    assert stored(world) is None


def test_switched_off_the_account_sweep_still_works(world):
    recorded(world, "s1")
    off = LearnerMemoryService(world.memory, enabled=False)
    assert run(off.forget_user("u1")) == 1
    assert stored(world) is None


def test_two_vivas_recorded_at_once_both_land(world):
    recorded(world, "s1")
    put_session(world, "u1", "s2")
    memory = Conflicting(world, failures=1)
    run(LearnerMemoryService(memory, enabled=True).record("u1", evidence("s2")))
    assert memory.writes == 2
    record = stored(world)
    assert [s.source_id for s in record.sources] == ["s1", "s2", "s3"]
    history = record.concepts["c-osmosis"].history
    assert [o.source_id for o in history] == ["s1", "s2", "s3"]


def test_a_conflict_on_every_attempt_is_unavailable_after_three_tries(world):
    put_session(world, "u1", "s1")
    memory = Conflicting(world, failures=99)
    with pytest.raises(RepositoryUnavailable):
        run(LearnerMemoryService(memory, enabled=True).record("u1", EVIDENCE))
    assert memory.writes == 3


@pytest.mark.parametrize("source_ids", [("s1",), ("s1", "s2")])
def test_forgetting_gives_up_after_three_conflicts(world, source_ids):
    recorded(world, *source_ids)
    memory = Conflicting(world, failures=99)
    service = LearnerMemoryService(memory, enabled=True)
    with pytest.raises(RepositoryUnavailable):
        run(service.forget("u1", "viva", "s1", REF))
    assert memory.writes == 3


def test_forgetting_retries_after_a_conflict(world):
    recorded(world, "s1", "s2")
    memory = Conflicting(world, failures=1)
    run(LearnerMemoryService(memory, enabled=True).forget("u1", "viva", "s1", REF))
    assert memory.writes == 2
    record = stored(world)
    assert [s.source_id for s in record.sources] == ["s2", "s3"]
    history = record.concepts["c-osmosis"].history
    assert [o.source_id for o in history] == ["s2", "s3"]


def test_a_deleted_viva_is_not_remembered(world):
    service = LearnerMemoryService(world.memory, enabled=True)
    with pytest.raises(SourceGone):
        run(service.record("u1", EVIDENCE))


def test_a_deleted_account_is_not_remembered(world):
    put_session(world, "u1", "s1")
    tombstone(world, "u1")
    service = LearnerMemoryService(world.memory, enabled=True)
    with pytest.raises(AccountClosed):
        run(service.record("u1", EVIDENCE))


def test_forgetting_the_last_viva_deletes_the_item(world):
    service = recorded(world, "s1")
    run(service.forget("u1", "viva", "s1", REF))
    assert stored(world) is None


def test_forgetting_one_of_two_vivas_keeps_the_other(world):
    service = recorded(world, "s1", "s2")
    # The viva is already deleted on the second pass of a viva deletion.
    world.client.delete_item(
        TableName="test-sessions",
        Key={"pk": {"S": "USER#u1"}, "sk": {"S": "SESSION#s1"}},
    )
    run(service.forget("u1", "viva", "s1", REF))
    record = stored(world)
    assert [s.source_id for s in record.sources] == ["s2"]
    assert [o.source_id for o in record.concepts["c-osmosis"].history] == ["s2"]


def test_forgetting_what_was_never_recorded_is_quiet(world):
    service = LearnerMemoryService(world.memory, enabled=True)
    run(service.forget("u1", "viva", "s1", REF))
    assert stored(world) is None

    recorded(world, "s1")
    before = stored(world).revision
    run(service.forget("u1", "viva", "other", REF))
    assert stored(world).revision == before


def test_no_memory_table_means_no_memory(monkeypatch):
    monkeypatch.setattr(settings, "MEMORY_TABLE_NAME", None)

    async def unused() -> None:
        raise AssertionError("storage was touched")

    monkeypatch.setattr("app.api.deps.init_db", unused)
    assert run(get_learner_memory()) is None


@pytest.mark.parametrize("enabled", [True, False])
def test_the_provider_uses_the_configured_tables(world, monkeypatch, enabled):
    monkeypatch.setattr(settings, "MEMORY_TABLE_NAME", "test-memory")
    monkeypatch.setattr(settings, "LEARNER_MEMORY_ENABLED", enabled)
    monkeypatch.setattr("app.api.deps.get_repository", lambda: world.sessions)

    async def ready() -> None:
        pass

    monkeypatch.setattr("app.api.deps.init_db", ready)
    service = run(get_learner_memory())
    assert service.enabled is enabled
    assert service.repository.table_name == "test-memory"
    assert service.repository.sessions_table_name == "test-sessions"
