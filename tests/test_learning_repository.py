"""A memory write lands only while the account is open and the viva exists."""

import asyncio
import datetime
import json
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

from app.db.account_fence import AccountClosed, deleted_account_key
from app.db.learning_repository import (
    MAX_RECORD_BYTES,
    LearningConflict,
    LearningRepository,
    SourceGone,
    learning_key,
)
from app.db.session_repository import (
    RepositoryUnavailable,
    SessionRepository,
    item_size_bytes,
)
from app.domain.learning import (
    HISTORY_LENGTH,
    MAX_CONCEPT_NAME,
    MAX_CONCEPTS,
    MAX_SOURCES,
    SLUG_MAX,
    ChapterLearning,
    ChapterRef,
    ConceptLearning,
    EvidenceFinding,
    LearningEvidence,
    Observation,
    SourceRef,
    merge_evidence,
)
from app.evaluation.contracts import Stage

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


def evidence(
    source_id: str,
    at: datetime.datetime,
    chapter: ChapterRef = REF,
    **stages: Stage,
) -> LearningEvidence:
    return LearningEvidence(
        source="viva",
        source_id=source_id,
        at=at,
        chapter=chapter,
        subject_name="Science",
        chapter_name="Life Processes",
        findings=[
            EvidenceFinding(
                concept_key=key, name=key, stage=stage, support="independent"
            )
            for key, stage in stages.items()
        ],
    )


def new_record(chapter: ChapterRef = REF) -> ChapterLearning:
    return merge_evidence(
        None, evidence("s1", T0, chapter, **{"c-osmosis": "building"}), T0
    )


def saved(world, user_id: str = "u1", chapter: ChapterRef = REF) -> ChapterLearning:
    record = new_record(chapter)
    run(world.memory.save(user_id, record, session_id=None))
    return record


def stored(world, user_id: str = "u1") -> ChapterLearning | None:
    return run(world.memory.get(user_id, REF, consistent=True))


def test_a_saved_record_reads_back_with_its_revision(world):
    put_session(world, "u1", "s1")
    record = new_record()
    run(world.memory.save("u1", record, session_id="s1"))
    assert record.revision != 0
    assert stored(world) == record
    assert "c-osmosis" in record.concepts


def test_a_chapter_never_recorded_reads_as_none(world):
    assert stored(world) is None


def test_a_write_is_refused_once_the_viva_is_deleted(world):
    record = new_record()
    with pytest.raises(SourceGone):
        run(world.memory.save("u1", record, session_id="s-missing"))
    assert stored(world) is None
    assert record.revision == 0


def test_another_users_viva_does_not_allow_the_write(world):
    put_session(world, "u2", "s1")
    with pytest.raises(SourceGone):
        run(world.memory.save("u1", new_record(), session_id="s1"))


def test_a_write_is_refused_once_the_account_is_deleted(world):
    put_session(world, "u1", "s1")
    tombstone(world, "u1")
    with pytest.raises(AccountClosed):
        run(world.memory.save("u1", new_record(), session_id="s1"))
    assert stored(world) is None


def test_a_closed_account_is_reported_before_a_missing_viva(world):
    tombstone(world, "u1")
    with pytest.raises(AccountClosed):
        run(world.memory.save("u1", new_record(), session_id="s-missing"))
    assert stored(world) is None


def test_a_stale_writer_gets_a_conflict(world):
    put_session(world, "u1", "s1")
    saved(world)
    first, second = stored(world), stored(world)
    run(world.memory.save("u1", first, session_id="s1"))
    with pytest.raises(LearningConflict):
        run(world.memory.save("u1", second, session_id="s1"))
    assert stored(world).revision == first.revision
    assert first.revision not in (0, second.revision)


def test_a_second_first_write_gets_a_conflict(world):
    saved(world)
    with pytest.raises(LearningConflict):
        run(world.memory.save("u1", new_record(), session_id=None))


def test_a_save_without_a_session_checks_only_the_account(world):
    record = saved(world)
    before = stored(world).revision
    assert before != 0
    tombstone(world, "u1")
    with pytest.raises(AccountClosed):
        run(world.memory.save("u1", record, session_id=None))
    assert stored(world).revision == before


def test_an_unreadable_record_reads_as_empty_and_can_be_replaced(world, caplog):
    put_session(world, "u1", "s1")
    world.client.put_item(
        TableName="test-memory",
        Item={
            **learning_key("u1", REF),
            "data": {"S": "{not json"},
            "revision": {"N": "3"},
        },
    )
    unreadable = stored(world)
    assert unreadable.concepts == {} and unreadable.revision == 3
    assert [r.getMessage() for r in caplog.records if r.name.startswith("app.")] == [
        "event=learner_memory_unreadable"
    ]
    assert run(world.memory.list_for_user("u1")) == []

    merged = merge_evidence(
        unreadable, evidence("s1", T0, **{"c-osmosis": "building"}), T0
    )
    run(world.memory.save("u1", merged, session_id="s1"))
    replaced = stored(world)
    assert replaced.revision not in (0, 3)
    assert (replaced.subject_name, replaced.chapter_name) == (
        "Science",
        "Life Processes",
    )
    assert "c-osmosis" in replaced.concepts


def test_an_item_with_no_data_is_unreadable(world, caplog):
    world.client.put_item(
        TableName="test-memory",
        Item={**learning_key("u1", REF), "revision": {"N": "3"}},
    )
    unreadable = stored(world)
    assert unreadable.concepts == {} and unreadable.revision == 3
    assert run(world.memory.list_for_user("u1")) == []
    assert [r.getMessage() for r in caplog.records if r.name.startswith("app.")] == [
        "event=learner_memory_unreadable"
    ] * 2


def test_a_concept_with_no_history_makes_the_record_unreadable(world, caplog):
    record = merge_evidence(
        None, evidence("s1", T0, **{"c-osmosis": "building"}), T0
    ).model_dump(mode="json")
    record["concepts"]["c-osmosis"]["history"] = []
    world.client.put_item(
        TableName="test-memory",
        Item={
            **learning_key("u1", REF),
            "data": {"S": json.dumps(record)},
            "revision": {"N": "3"},
        },
    )
    unreadable = stored(world)
    assert unreadable.concepts == {} and unreadable.revision == 3
    assert "event=learner_memory_unreadable" in caplog.text


CHAPTERS = [
    REF,
    ChapterRef(subject_id="science", class_level=9, chapter_id="ch-05-cells"),
    # Shares its first letters with "science", so the prefix must end in "#".
    ChapterRef(subject_id="science-lab", class_level=10, chapter_id="ch-01-acids"),
]


def test_listing_returns_one_subject_or_all(world):
    for chapter in CHAPTERS:
        saved(world, chapter=chapter)
    everything = run(world.memory.list_for_user("u1"))
    science = run(world.memory.list_for_user("u1", "science"))
    assert {r.chapter_id for r in everything} == {c.chapter_id for c in CHAPTERS}
    assert {r.chapter_id for r in science} == {c.chapter_id for c in CHAPTERS[:2]}
    assert all(r.revision != 0 for r in everything)


def test_listing_reads_every_page(world, monkeypatch):
    for chapter in CHAPTERS:
        saved(world, chapter=chapter)
    query = world.client.query
    monkeypatch.setattr(world.client, "query", lambda **kw: query(**kw, Limit=1))
    assert len(run(world.memory.list_for_user("u1"))) == 3


def test_listing_does_not_return_another_users_records(world):
    saved(world, "u2")
    assert run(world.memory.list_for_user("u1")) == []


def test_deleting_a_record_needs_the_current_revision(world):
    saved(world)
    stale, latest = stored(world), stored(world)
    run(world.memory.save("u1", latest, session_id=None))
    with pytest.raises(LearningConflict):
        run(world.memory.delete("u1", stale))
    assert stored(world).revision == latest.revision
    assert latest.revision not in (0, stale.revision)
    run(world.memory.delete("u1", latest))
    assert stored(world) is None


def test_deleting_a_record_is_refused_once_the_account_is_deleted(world):
    record = saved(world)
    tombstone(world, "u1")
    with pytest.raises(AccountClosed):
        run(world.memory.delete("u1", record))


def test_the_user_sweep_removes_every_record_and_nothing_else(world):
    put_session(world, "u1", "s1")
    for chapter in CHAPTERS[:2]:
        saved(world, chapter=chapter)
    saved(world, "u2")
    assert run(world.memory.delete_user("u1")) == 2
    assert run(world.memory.list_for_user("u1")) == []
    assert stored(world, "u2") is not None
    assert world.client.scan(TableName="test-sessions")["Count"] == 1


def test_a_record_at_the_caps_fits_the_byte_budget(world):
    source_ids = [f"{n:020d}-{n:032x}" for n in range(MAX_SOURCES)]
    assert len(source_ids[0]) == 53
    # Longest values throughout, and a time that serialises with microseconds.
    at = T0.replace(microsecond=123456)
    history = [
        Observation(
            source="viva",
            source_id=source_id,
            at=at,
            stage="extending",
            support="explained_to_them",
        )
        for source_id in source_ids[:HISTORY_LENGTH]
    ]
    keys = [
        "c-" + chr(0x0915 + n % 30) + chr(0x0915 + n // 30) + "क" * (SLUG_MAX - 2)
        for n in range(MAX_CONCEPTS)
    ]
    record = ChapterLearning(
        class_level=10,
        subject_id=REF.subject_id,
        subject_name="विज्ञान",
        chapter_id=REF.chapter_id,
        chapter_name="जैव प्रक्रम",
        updated_at=at,
        sources=[SourceRef(source="viva", source_id=s, at=at) for s in source_ids],
        concepts={
            key: ConceptLearning(key=key, name="क" * MAX_CONCEPT_NAME, history=history)
            for key in keys
        },
    )
    assert len(record.concepts) == MAX_CONCEPTS
    run(world.memory.save("u1", record, session_id=None))
    item = world.client.get_item(TableName="test-memory", Key=learning_key("u1", REF))[
        "Item"
    ]
    assert item_size_bytes(item) <= MAX_RECORD_BYTES


@pytest.mark.parametrize(
    "error",
    [
        ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException"}},
            "TransactWriteItems",
        ),
        ClientError(
            {
                "Error": {"Code": "TransactionCanceledException"},
                "CancellationReasons": [{"Code": "ThrottlingError"}, {"Code": "None"}],
            },
            "TransactWriteItems",
        ),
        EndpointConnectionError(endpoint_url="https://dynamodb.invalid"),
    ],
)
def test_storage_errors_surface_as_repository_unavailable(error):
    def fail(**kwargs):
        raise error

    client = SimpleNamespace(transact_write_items=fail, get_item=fail, query=fail)
    memory = LearningRepository(client, "test-memory", "test-sessions")
    record = new_record()
    with pytest.raises(RepositoryUnavailable):
        run(memory.save("u1", record, session_id="s1"))
    assert record.revision == 0
    with pytest.raises(RepositoryUnavailable):
        run(memory.delete("u1", record))
    with pytest.raises(RepositoryUnavailable):
        run(memory.get("u1", REF, consistent=False))
    with pytest.raises(RepositoryUnavailable):
        run(memory.list_for_user("u1"))


def colliding_memory(*codes: str) -> LearningRepository:
    """A repository whose transactions are cancelled for these reasons."""

    def cancel(**kwargs):
        raise ClientError(
            {
                "Error": {"Code": "TransactionCanceledException"},
                "CancellationReasons": [{"Code": code} for code in codes],
            },
            "TransactWriteItems",
        )

    client = SimpleNamespace(transact_write_items=cancel)
    return LearningRepository(client, "test-memory", "test-sessions")


def test_a_save_that_collides_with_another_transaction_is_a_conflict():
    record = new_record()
    # On the viva check: a collision counts wherever it happened.
    memory = colliding_memory("None", "None", "TransactionConflict")
    with pytest.raises(LearningConflict):
        run(memory.save("u1", record, session_id="s1"))
    assert record.revision == 0


def test_a_delete_that_collides_with_another_transaction_is_a_conflict():
    memory = colliding_memory("TransactionConflict", "None")
    with pytest.raises(LearningConflict):
        run(memory.delete("u1", new_record()))
