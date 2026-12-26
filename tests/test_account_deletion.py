"""DELETE /api/v1/me through the HTTP API, over a moto table and a moto user pool.

The real services and repositories run; only the token check is replaced by
`signed_in`, which plays the part of a verified access token (its `sub` and
`username`). After deletion the same identity keeps being sent, which is what
an old access token does until it expires.
"""

import asyncio
import datetime
import logging
import threading
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from moto import mock_aws

from app.api.deps import (
    get_account_repository,
    get_account_service,
    get_active_user,
    get_group_service,
    get_profile_service,
)
from app.api.v1.me import limiter
from app.core.auth import get_current_user
from app.core.auth.cognito_admin import CognitoUserDirectory
from app.core.config import settings
from app.db.account_fence import AccountClosed
from app.db.account_repository import AccountRepository
from app.db.assignment_repository import AssignmentRepository, AssignmentResult
from app.db.group_repository import GroupMember, GroupRepository
from app.db.learning_repository import LearningRepository
from app.db.profile_repository import ProfileRepository, UserProfile
from app.db.session_repository import RepositoryUnavailable, SessionRepository
from app.domain.learning import ChapterRef, EvidenceFinding, LearningEvidence
from app.main import app
from app.services.account_service import AccountService
from app.services.group_service import GroupService
from app.services.learner_memory_service import LearnerMemoryService
from app.services.profile_service import ProfileService

TABLE = "test-sessions"
MEMORY_TABLE = "test-memory"
REGION = "ap-south-1"
NOW = datetime.datetime(2026, 12, 9, 9, 0, tzinfo=datetime.UTC)
GROUP_A = "a" * 32
GROUP_B = "b" * 32
GROUP_C = "c" * 32
PHONE = "+919876543210"


def run(coroutine):
    return asyncio.run(coroutine)


class World(SimpleNamespace):
    """The moto table and pool, the real stack over them, and who is signed in."""

    def as_user(self, user_id: str, username: str) -> TestClient:
        self.identity.user_id = user_id
        self.identity.username = username
        return TestClient(app)

    def keys(self) -> set[tuple[str, str]]:
        items = self.client.scan(TableName=TABLE)["Items"]
        return {(i["pk"]["S"], i["sk"]["S"]) for i in items}

    def memory_keys(self, user_id: str) -> set[str]:
        items = self.client.query(
            TableName=MEMORY_TABLE,
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": {"S": f"USER#{user_id}"}},
        )["Items"]
        return {item["sk"]["S"] for item in items}

    def cognito_user_exists(self, username: str) -> bool:
        try:
            self.cognito.admin_get_user(UserPoolId=self.pool_id, Username=username)
        except ClientError as error:
            assert error.response["Error"]["Code"] == "UserNotFoundException"
            return False
        return True

    # ---------------------------------------------------------------- seeding

    def add_cognito_user(self, username: str) -> None:
        self.cognito.admin_create_user(UserPoolId=self.pool_id, Username=username)

    def add_profile(self, user_id: str, **fields) -> None:
        run(
            self.profiles.save(
                user_id, UserProfile(name=user_id, phone_number=PHONE, **fields)
            )
        )

    def add_viva(self, user_id: str, session_id: str) -> None:
        """A session and its transcript; only the keys matter for deletion."""
        for sk in (f"SESSION#{session_id}", f"TRANSCRIPT#{session_id}"):
            self.client.put_item(
                TableName=TABLE,
                Item={
                    "pk": {"S": f"USER#{user_id}"},
                    "sk": {"S": sk},
                    "data": {"S": "{}"},
                },
            )

    def add_group(self, owner_id: str, group_id: str, code: str) -> None:
        from app.db.group_repository import Group

        run(
            self.groups.create_group(
                Group(
                    group_id=group_id,
                    name="Class 9-A",
                    owner_id=owner_id,
                    owner_name=owner_id,
                    owner_type="teacher",
                    class_level=9,
                    join_code=code,
                    created_at=NOW,
                )
            )
        )
        self.codes[group_id] = code

    def join(self, student_id: str, group_id: str) -> None:
        member = GroupMember(
            student_id=student_id, name=student_id, class_level=9, joined_at=NOW
        )
        assert run(self.groups.add_member(group_id, self.codes[group_id], member, 200))

    def set_viva(self, group_id: str, assignment_id: str) -> None:
        """The assignment item and its class insight; results need the first."""
        for sk in (f"ASSIGN#{assignment_id}", f"INSIGHT#{assignment_id}"):
            self.client.put_item(
                TableName=TABLE,
                Item={
                    "pk": {"S": f"GROUP#{group_id}"},
                    "sk": {"S": sk},
                    "data": {"S": "{}"},
                },
            )

    def finish(self, student_id: str, group_id: str, assignment_id: str) -> None:
        result = AssignmentResult(
            assignment_id=assignment_id,
            student_id=student_id,
            student_name=student_id,
            session_id=f"s-{student_id}-{assignment_id}",
            completed_at=NOW,
        )
        assert run(self.assignments.record_result(group_id, result))


def _make_requests_atomic(client) -> None:
    """Run one moto request at a time, as DynamoDB applies each request whole.

    The repositories call boto3 through `asyncio.to_thread`, so overlapping
    deletes reach moto from two threads. moto's TransactWriteItems deep-copies
    the table while the other thread writes to it, and fails with "dictionary
    changed size during iteration". Real DynamoDB has no such race; requests
    still interleave here, which is what the overlap test checks.
    """
    lock = threading.Lock()
    send = client._make_api_call

    def atomic(operation_name, params):
        with lock:
            return send(operation_name, params)

    client._make_api_call = atomic


@pytest.fixture
def world():
    with mock_aws():
        client = boto3.client("dynamodb", region_name=REGION)
        _make_requests_atomic(client)
        for table_name in (TABLE, MEMORY_TABLE):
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
        cognito = boto3.client("cognito-idp", region_name=REGION)
        pool_id = cognito.create_user_pool(PoolName="test-users")["UserPool"]["Id"]

        profiles = ProfileRepository(client, TABLE)
        groups = GroupRepository(client, TABLE)
        assignments = AssignmentRepository(client, TABLE)
        accounts = AccountRepository(client, TABLE)
        directory = CognitoUserDirectory(cognito, pool_id)
        memory = LearnerMemoryService(
            LearningRepository(client, MEMORY_TABLE, TABLE), enabled=True
        )
        service = AccountService(
            accounts=accounts,
            groups=groups,
            group_service=GroupService(groups, profiles),
            assignments=assignments,
            directory=directory,
            memory=memory,
        )
        identity = SimpleNamespace(user_id="nobody", username="nobody")
        app.dependency_overrides[get_current_user] = lambda: identity
        app.dependency_overrides[get_account_service] = lambda: service
        app.dependency_overrides[get_account_repository] = lambda: accounts
        app.dependency_overrides[get_profile_service] = lambda: ProfileService(
            profiles, groups
        )
        app.dependency_overrides[get_group_service] = lambda: service.group_service
        limiter.reset()

        yield World(
            client=client,
            cognito=cognito,
            pool_id=pool_id,
            identity=identity,
            profiles=profiles,
            groups=groups,
            assignments=assignments,
            directory=directory,
            memory=memory,
            service=service,
            codes={},
        )
        app.dependency_overrides.clear()
        limiter.reset()
        client.close()


def user_keys(world: World, user_id: str) -> set[tuple[str, str]]:
    return {key for key in world.keys() if key[0] == f"USER#{user_id}"}


# ------------------------------------------------------------------ students


@pytest.fixture
def classroom(world):
    """Two students in two of a teacher's groups, each with a finished set viva."""
    world.add_cognito_user("riya-username")
    world.add_cognito_user("aman-username")
    world.add_profile("teacher", account_type="teacher")
    world.add_profile("riya", class_level=9)
    world.add_profile("aman", class_level=9)
    world.add_viva("riya", "s1")
    world.add_viva("riya", "s2")
    world.add_viva("aman", "s3")
    world.add_group("teacher", GROUP_A, "K7QX2M")
    world.add_group("teacher", GROUP_B, "P4RT9W")
    for group_id in (GROUP_A, GROUP_B):
        world.join("riya", group_id)
        world.join("aman", group_id)
        world.set_viva(group_id, "v1")
        world.finish("riya", group_id, "v1")
        world.finish("aman", group_id, "v1")
    return world


def test_deleting_a_student_removes_their_data_and_their_copies_in_groups(classroom):
    world = classroom
    assert len(user_keys(world, "riya")) == 9

    response = world.as_user("riya", "riya-username").delete("/api/v1/me")

    assert response.status_code == 204
    assert response.content == b""
    assert user_keys(world, "riya") == set()
    remaining = world.keys()
    for group_id in (GROUP_A, GROUP_B):
        assert (f"GROUP#{group_id}", "MEMBER#riya") not in remaining
        assert (f"GROUP#{group_id}", "RESULT#v1#riya") not in remaining
        # The class insight may describe her; it is a cache and is rebuilt.
        assert (f"GROUP#{group_id}", "INSIGHT#v1") not in remaining
        # The teacher's group and the other student are untouched.
        assert (f"GROUP#{group_id}", "MEMBER#aman") in remaining
        assert (f"GROUP#{group_id}", "RESULT#v1#aman") in remaining
        assert (f"GROUP#{group_id}", "ASSIGN#v1") in remaining
        assert run(world.groups.get_group(group_id)).member_count == 1
    assert len(user_keys(world, "aman")) == 7
    assert run(world.profiles.get("teacher")) is not None
    assert not world.cognito_user_exists("riya-username")
    assert world.cognito_user_exists("aman-username")


def test_results_kept_after_leaving_a_group_are_deleted_too(classroom):
    world = classroom
    # Leaving keeps the result for the teacher; deleting the account does not.
    world.as_user("riya", "riya-username").delete(f"/api/v1/groups/joined/{GROUP_A}")
    assert (f"GROUP#{GROUP_A}", "RESULT#v1#riya") in world.keys()

    assert (
        world.as_user("riya", "riya-username").delete("/api/v1/me").status_code == 204
    )

    assert (f"GROUP#{GROUP_A}", "RESULT#v1#riya") not in world.keys()
    assert user_keys(world, "riya") == set()


# ------------------------------------------------------------ learner memory


def learned(session_id: str, chapter_id: str) -> LearningEvidence:
    return LearningEvidence(
        source="viva",
        source_id=session_id,
        at=NOW,
        chapter=ChapterRef(subject_id="science", class_level=9, chapter_id=chapter_id),
        subject_name="Science",
        chapter_name=chapter_id,
        findings=[
            EvidenceFinding(
                concept_key="c-osmosis",
                name="Osmosis",
                stage="building",
                support="independent",
            )
        ],
    )


@pytest.fixture
def remembered(classroom):
    """Two chapters remembered about Riya and one about Aman."""
    for user_id, session_id, chapter_id in (
        ("riya", "s1", "ch-01"),
        ("riya", "s2", "ch-02"),
        ("aman", "s3", "ch-01"),
    ):
        run(classroom.memory.record(user_id, learned(session_id, chapter_id)))
    assert len(classroom.memory_keys("riya")) == 2
    return classroom


def test_deleting_an_account_removes_its_learner_records(remembered, caplog):
    world = remembered
    with caplog.at_level(logging.INFO):
        response = world.as_user("riya", "riya-username").delete("/api/v1/me")

    assert response.status_code == 204
    assert world.memory_keys("riya") == set()
    assert world.memory_keys("aman") == {"LEARN#science#9#ch-01"}
    assert "memory=2" in caplog.text


def test_deleting_an_account_removes_them_with_memory_switched_off(remembered):
    world = remembered
    world.memory.enabled = False

    response = world.as_user("riya", "riya-username").delete("/api/v1/me")

    assert response.status_code == 204
    assert world.memory_keys("riya") == set()


def test_a_memory_write_after_account_deletion_is_refused(remembered):
    world = remembered
    assert (
        world.as_user("riya", "riya-username").delete("/api/v1/me").status_code == 204
    )
    # Put the viva back, so that only the deleted account can refuse the write.
    world.add_viva("riya", "s1")

    with pytest.raises(AccountClosed):
        run(world.memory.record("riya", learned("s1", "ch-01")))

    assert world.memory_keys("riya") == set()


def test_a_retry_after_the_memory_sweep_failed_finishes_the_job(
    remembered, monkeypatch
):
    world = remembered
    real = world.memory.forget_user

    async def unavailable(user_id):
        raise RepositoryUnavailable("Memory storage is unavailable")

    api = world.as_user("riya", "riya-username")
    monkeypatch.setattr(world.memory, "forget_user", unavailable)
    assert api.delete("/api/v1/me").status_code == 503
    assert world.cognito_user_exists("riya-username")

    monkeypatch.setattr(world.memory, "forget_user", real)
    assert api.delete("/api/v1/me").status_code == 204
    assert world.memory_keys("riya") == set()
    assert not world.cognito_user_exists("riya-username")


def test_the_account_service_is_given_memory_even_when_it_is_switched_off(
    world, monkeypatch
):
    async def ready() -> None:
        pass

    monkeypatch.setattr(settings, "MEMORY_TABLE_NAME", MEMORY_TABLE)
    monkeypatch.setattr(settings, "LEARNER_MEMORY_ENABLED", False)
    monkeypatch.setattr("app.api.deps.init_db", ready)
    monkeypatch.setattr(
        "app.api.deps.get_repository", lambda: SessionRepository(world.client, TABLE)
    )
    monkeypatch.setattr("app.api.deps.get_user_directory", lambda: world.directory)

    service = run(get_account_service(world.identity))

    assert isinstance(service.memory, LearnerMemoryService)
    assert service.memory.repository.table_name == MEMORY_TABLE


# ------------------------------------------------------------------ teachers


def test_deleting_a_teacher_deletes_the_groups_they_own(classroom):
    world = classroom
    world.add_cognito_user("teacher-username")
    # Another teacher's group, which Aman is also in, must survive.
    world.add_profile("other-teacher", account_type="teacher")
    world.add_group("other-teacher", GROUP_C, "Z9Y8X7")
    world.join("aman", GROUP_C)

    response = world.as_user("teacher", "teacher-username").delete("/api/v1/me")

    assert response.status_code == 204
    remaining = world.keys()
    assert user_keys(world, "teacher") == set()
    for group_id in (GROUP_A, GROUP_B):
        assert not any(pk == f"GROUP#{group_id}" for pk, _ in remaining)
        assert ("USER#aman", f"MEMBEROF#{group_id}") not in remaining
        assert ("USER#aman", f"DONE#{group_id}#v1") not in remaining
    assert ("JOINCODE#K7QX2M", "JOINCODE") not in remaining
    assert ("JOINCODE#P4RT9W", "JOINCODE") not in remaining
    # Students keep their own accounts, vivas and other groups.
    assert ("USER#aman", "PROFILE") in remaining
    assert ("USER#aman", "SESSION#s3") in remaining
    assert ("USER#aman", f"MEMBEROF#{GROUP_C}") in remaining
    assert run(world.groups.get_group(GROUP_C)) is not None
    assert not world.cognito_user_exists("teacher-username")


# ------------------------------------------------------------- Google users


def test_a_google_user_is_deleted_by_their_cognito_username(world):
    username = "Google_118234567890123456789"
    world.add_cognito_user(username)
    world.add_profile("google-sub", class_level=8)
    world.add_viva("google-sub", "s1")

    response = world.as_user("google-sub", username).delete("/api/v1/me")

    assert response.status_code == 204
    assert user_keys(world, "google-sub") == set()
    assert not world.cognito_user_exists(username)


# ------------------------------------------------------------- idempotency


def test_a_second_call_finishes_nothing_more_and_still_returns_204(classroom):
    world = classroom
    api = world.as_user("riya", "riya-username")
    assert api.delete("/api/v1/me").status_code == 204

    assert api.delete("/api/v1/me").status_code == 204
    assert user_keys(world, "riya") == set()


def test_a_retry_after_cognito_failed_finishes_the_job(classroom, monkeypatch):
    world = classroom
    real = world.cognito.admin_delete_user
    calls = {"n": 0}

    def flaky(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ClientError(
                {"Error": {"Code": "TooManyRequestsException", "Message": "slow"}},
                "AdminDeleteUser",
            )
        return real(**kwargs)

    monkeypatch.setattr(world.cognito, "admin_delete_user", flaky)
    api = world.as_user("riya", "riya-username")

    first = api.delete("/api/v1/me")
    assert first.status_code == 503
    # The data went first; the account is still there to retry against.
    assert user_keys(world, "riya") == set()
    assert world.cognito_user_exists("riya-username")

    assert api.delete("/api/v1/me").status_code == 204
    assert not world.cognito_user_exists("riya-username")


def test_a_retry_after_a_group_was_half_deleted_finishes_the_job(
    classroom, monkeypatch
):
    """The group vanished but its contents were not removed: the retry removes them."""
    world = classroom
    world.add_cognito_user("teacher-username")
    real = world.groups._transact
    calls = {"n": 0}

    async def flaky(items):
        calls["n"] += 1
        # Call 1 removes the first group and its code; call 2 is its contents.
        if calls["n"] == 2:
            raise RepositoryUnavailable("Group storage is unavailable")
        await real(items)

    monkeypatch.setattr(world.groups, "_transact", flaky)
    api = world.as_user("teacher", "teacher-username")

    assert api.delete("/api/v1/me").status_code == 503
    assert world.cognito_user_exists("teacher-username")

    assert api.delete("/api/v1/me").status_code == 204
    remaining = world.keys()
    assert not any(pk.startswith("GROUP#") for pk, _ in remaining)
    assert not any(pk.startswith("JOINCODE#") for pk, _ in remaining)
    assert user_keys(world, "teacher") == set()
    for student in ("riya", "aman"):
        assert not any(
            sk.startswith(("MEMBEROF#", "DONE#")) for _, sk in user_keys(world, student)
        )
    assert not world.cognito_user_exists("teacher-username")


def test_a_retry_after_storage_failed_midway_finishes_the_job(classroom, monkeypatch):
    world = classroom
    accounts = world.service.accounts
    real = accounts.delete_items
    calls = {"n": 0}

    async def flaky(keys):
        calls["n"] += 1
        if calls["n"] == 1:
            await real(keys[:3])
            raise RepositoryUnavailable("Storage is unavailable")
        return await real(keys)

    monkeypatch.setattr(accounts, "delete_items", flaky)
    api = world.as_user("riya", "riya-username")

    assert api.delete("/api/v1/me").status_code == 503
    assert user_keys(world, "riya")

    assert api.delete("/api/v1/me").status_code == 204
    assert user_keys(world, "riya") == set()
    assert not world.cognito_user_exists("riya-username")


# ------------------------------------------------------- old access tokens


def test_an_old_token_is_refused_after_deletion(classroom):
    world = classroom
    api = world.as_user("riya", "riya-username")
    assert api.delete("/api/v1/me").status_code == 204

    for method, path, body in [
        ("get", "/api/v1/me", None),
        # Must not be able to recreate the profile and carry on.
        (
            "put",
            "/api/v1/me",
            {"name": "Riya", "phone_number": PHONE, "class_level": 9},
        ),
        ("get", "/api/v1/groups/joined", None),
        ("get", "/api/v1/viva/history", None),
        ("post", "/api/v1/groups/join", {"code": "K7QX2M"}),
    ]:
        response = api.request(method, path, json=body)
        assert response.status_code == 401, (method, path)
        assert response.json()["detail"]["code"] == "ACCOUNT_DELETED"

    assert user_keys(world, "riya") == set()
    assert (f"GROUP#{GROUP_A}", "MEMBER#riya") not in world.keys()


def test_deleting_one_account_does_not_lock_out_another(classroom):
    world = classroom
    assert (
        world.as_user("riya", "riya-username").delete("/api/v1/me").status_code == 204
    )

    response = world.as_user("aman", "aman-username").get("/api/v1/me")

    assert response.status_code == 200
    assert response.json()["onboarding_complete"] is True


def test_a_new_user_without_a_profile_can_still_onboard(world):
    api = world.as_user("brand-new", "brand-new-username")

    assert api.get("/api/v1/me").status_code == 200
    saved = api.put(
        "/api/v1/me", json={"name": "Neha", "phone_number": PHONE, "class_level": 7}
    )
    assert saved.status_code == 200


# ------------------------------------------------------------ auth and logs


def test_deleting_an_account_requires_authentication():
    assert TestClient(app).delete("/api/v1/me").status_code == 401


def test_the_log_line_has_counts_only(classroom, caplog):
    world = classroom
    with caplog.at_level(logging.INFO):
        response = world.as_user("riya", "riya-username").delete("/api/v1/me")

    assert response.status_code == 204
    lines = [
        r.getMessage() for r in caplog.records if "account_deleted" in r.getMessage()
    ]
    assert len(lines) == 1
    assert "items=" in lines[0]
    text = caplog.text
    for secret in ("riya", "riya-username", PHONE, "K7QX2M"):
        assert secret not in text


# ------------------------------------------------- found in independent review


def fail_second_transaction(world, monkeypatch, code="ThrottlingError"):
    """Let the group and its code go, then cancel the first content batch."""
    real = world.groups.client.transact_write_items
    calls = {"n": 0}

    def flaky(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ClientError(
                {
                    "Error": {"Code": "TransactionCanceledException", "Message": "x"},
                    "CancellationReasons": [{"Code": code}],
                },
                "TransactWriteItems",
            )
        return real(**kwargs)

    monkeypatch.setattr(world.groups.client, "transact_write_items", flaky)
    return calls


def test_a_throttled_group_cleanup_is_a_503_to_retry(classroom, monkeypatch):
    world = classroom
    world.add_cognito_user("teacher-username")
    fail_second_transaction(world, monkeypatch)
    api = world.as_user("teacher", "teacher-username")

    assert api.delete("/api/v1/me").status_code == 503
    monkeypatch.undo()
    assert api.delete("/api/v1/me").status_code == 204
    assert not any(pk.startswith("GROUP#") for pk, _ in world.keys())


def test_an_interrupted_group_delete_can_be_retried_and_does_not_linger(
    classroom, monkeypatch
):
    """Deleting one group by hand, not the account: the OWNS# entry goes last."""
    world = classroom
    fail_second_transaction(world, monkeypatch)
    api = world.as_user("teacher", "teacher-username")

    assert api.delete(f"/api/v1/groups/{GROUP_A}").status_code == 503
    monkeypatch.undo()
    assert ("USER#teacher", f"OWNS#{GROUP_A}") in world.keys()

    assert api.delete(f"/api/v1/groups/{GROUP_A}").status_code == 204
    assert not any(pk == f"GROUP#{GROUP_A}" for pk, _ in world.keys())
    assert ("USER#teacher", f"OWNS#{GROUP_A}") not in world.keys()
    assert ("USER#riya", f"MEMBEROF#{GROUP_A}") not in world.keys()


def test_listing_groups_finishes_an_interrupted_delete(classroom, monkeypatch):
    world = classroom
    fail_second_transaction(world, monkeypatch)
    api = world.as_user("teacher", "teacher-username")
    assert api.delete(f"/api/v1/groups/{GROUP_A}").status_code == 503
    monkeypatch.undo()

    listed = api.get("/api/v1/groups")

    assert [g["group_id"] for g in listed.json()] == [GROUP_B]
    assert not any(pk == f"GROUP#{GROUP_A}" for pk, _ in world.keys())
    assert ("USER#teacher", f"OWNS#{GROUP_A}") not in world.keys()


def test_a_leftover_owns_entry_does_not_block_switching_to_student(world):
    world.add_profile("teacher", account_type="teacher")
    # What an interrupted delete leaves: the entry, but no group.
    world.client.put_item(
        TableName=TABLE,
        Item={"pk": {"S": "USER#teacher"}, "sk": {"S": f"OWNS#{GROUP_A}"}},
    )

    response = world.as_user("teacher", "teacher-username").put(
        "/api/v1/me",
        json={"name": "Meera", "phone_number": PHONE, "class_level": 9},
    )

    assert response.status_code == 200
    assert response.json()["profile"]["account_type"] == "student"


def test_a_roster_entry_of_a_group_already_gone_is_removed(classroom):
    world = classroom
    # A half-deleted group: the group item is gone, its roster is not.
    world.client.delete_item(
        TableName=TABLE, Key={"pk": {"S": f"GROUP#{GROUP_A}"}, "sk": {"S": "META"}}
    )

    assert (
        world.as_user("riya", "riya-username").delete("/api/v1/me").status_code == 204
    )

    assert (f"GROUP#{GROUP_A}", "MEMBER#riya") not in world.keys()


def test_a_cognito_configuration_fault_is_a_500_not_a_retry(classroom, monkeypatch):
    world = classroom

    def denied(**kwargs):
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "no"}},
            "AdminUserGlobalSignOut",
        )

    monkeypatch.setattr(world.cognito, "admin_user_global_sign_out", denied)

    response = world.as_user("riya", "riya-username").delete("/api/v1/me")

    assert response.status_code == 500


def test_deleting_is_rate_limited(world):
    world.add_cognito_user("x-username")
    api = world.as_user("x", "x-username")

    codes = [api.delete("/api/v1/me").status_code for _ in range(6)]

    assert codes == [204] * 5 + [429]


def _dependency_calls(dependant):
    for sub in dependant.dependencies:
        yield sub.call
        yield from _dependency_calls(sub)


def test_every_signed_in_route_refuses_deleted_accounts():
    """A route that takes the token without the deleted-account check would let
    an old token back in. Only DELETE /me may, to finish an interrupted delete."""
    from fastapi.routing import APIRoute

    from app.api.v1 import assignments, groups, me, viva

    checked, unchecked = 0, []
    for module in (assignments, groups, me, viva):
        for route in module.router.routes:
            assert isinstance(route, APIRoute)
            calls = set(_dependency_calls(route.dependant))
            assert get_current_user in calls, route.path
            if get_active_user in calls:
                checked += 1
            else:
                unchecked.extend(
                    f"{method} {module.__name__}{route.path}"
                    for method in route.methods
                )

    assert unchecked == ["DELETE app.api.v1.me"]
    assert checked > 20


# ------------------------------------- Codex review: late writes, concurrency


def _transcript():
    from app.evaluation.contracts import Transcript

    return Transcript(
        source="gemini-live-v1",
        turns=[{"speaker": "student", "text": "Light gives energy to make food."}],
    )


def _viva_session(user_id: str):
    from app.db.models import VivaSession

    return VivaSession(
        user_id=user_id,
        student_name="Riya",
        title="Photosynthesis",
        topic="Photosynthesis",
        class_level="9",
    )


def test_writes_still_running_when_the_account_is_deleted_are_refused(classroom):
    """Each request here passed the deleted-account check before deletion began
    and writes afterwards: starting a viva, concluding one, saving the profile,
    joining a group, creating a group, finishing a set viva. Nothing sweeps
    again after deletion, so each must be refused by the write itself."""
    from app.db.account_fence import AccountClosed
    from app.db.group_repository import Group
    from app.db.session_repository import SessionRepository
    from app.db.transcript_repository import TranscriptRepository

    world = classroom
    world.add_cognito_user("teacher-username")
    session = _viva_session("riya")
    assert (
        world.as_user("riya", "riya-username").delete("/api/v1/me").status_code == 204
    )
    assert (
        world.as_user("teacher", "teacher-username").delete("/api/v1/me").status_code
        == 204
    )

    late_writes = [
        SessionRepository(world.client, TABLE).create_session(session),
        TranscriptRepository(world.client, TABLE).save(
            "riya", session.id, _transcript()
        ),
        world.profiles.save("riya", UserProfile(name="Riya", phone_number=PHONE)),
        world.groups.add_member(
            GROUP_C,
            "Z9Y8X7",
            GroupMember(student_id="riya", name="Riya", class_level=9, joined_at=NOW),
            200,
        ),
        world.groups.create_group(
            Group(
                group_id=GROUP_C,
                name="New class",
                owner_id="teacher",
                owner_name="Meera",
                owner_type="teacher",
                class_level=9,
                join_code="Z9Y8X7",
                created_at=NOW,
            )
        ),
    ]
    late_writes.append(
        # Her viva for the set assignment, concluding as she deletes.
        world.assignments.record_result(
            GROUP_A,
            AssignmentResult(
                assignment_id="v1",
                student_id="riya",
                session_id=session.id,
                completed_at=NOW,
            ),
        )
    )
    for write in late_writes:
        with pytest.raises(AccountClosed):
            run(write)

    assert user_keys(world, "riya") == set()
    assert user_keys(world, "teacher") == set()
    assert not any(pk == f"GROUP#{GROUP_C}" for pk, _ in world.keys())


def test_group_side_writes_still_running_when_the_group_goes_are_refused(classroom):
    """Setting a viva, recording a result and saving a class insight (a model
    call of several seconds) all check that the group still exists."""
    from app.db.assignment_repository import Assignment
    from app.db.group_repository import GroupNotFound
    from app.db.insight_repository import InsightRepository, StoredInsight

    world = classroom
    world.add_cognito_user("teacher-username")
    assert (
        world.as_user("teacher", "teacher-username").delete("/api/v1/me").status_code
        == 204
    )

    with pytest.raises(GroupNotFound):
        run(
            world.assignments.create_assignment(
                Assignment.model_construct(
                    assignment_id="v2",
                    group_id=GROUP_A,
                    title="Life",
                    # Not what is checked here, so built without validation.
                    curriculum_selection=None,
                    created_at=NOW,
                )
            )
        )
    with pytest.raises(GroupNotFound):
        run(
            InsightRepository(world.client, TABLE).save(
                GROUP_A,
                StoredInsight(
                    assignment_id="v1",
                    overview="",
                    strengths=[],
                    gaps=[],
                    students_to_support=[],
                    suggestions=[],
                    coverage_note="",
                    generator_id="test",
                    source_session_ids=[],
                    generated_at=NOW,
                ),
                result_removals=0,
            )
        )
    result = AssignmentResult(
        assignment_id="v1",
        student_id="aman",
        session_id="s-late",
        completed_at=NOW,
    )
    assert run(world.assignments.record_result(GROUP_A, result)) is False

    assert not any(pk == f"GROUP#{GROUP_A}" for pk, _ in world.keys())
    assert ("USER#aman", f"DONE#{GROUP_A}#v1") not in world.keys()


def test_a_request_that_slipped_past_the_check_gets_401_and_writes_nothing(
    classroom, monkeypatch
):
    """The HTTP view of the fence: the check is made to miss (as a request that
    passed it just before deletion did), and the write itself refuses."""
    world = classroom
    api = world.as_user("riya", "riya-username")
    assert api.delete("/api/v1/me").status_code == 204

    async def not_deleted(user_id):
        return False

    monkeypatch.setattr(world.service.accounts, "is_deleted", not_deleted)

    # Saving the profile would otherwise bring the account back.
    response = api.put(
        "/api/v1/me", json={"name": "Riya", "phone_number": PHONE, "class_level": 9}
    )
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "ACCOUNT_DELETED"
    # Joining is refused before any write here (no student profile is left);
    # a join already past that point is stopped by the fence (test above).
    assert api.post("/api/v1/groups/join", json={"code": "K7QX2M"}).status_code in (
        401,
        403,
    )

    assert user_keys(world, "riya") == set()
    assert (f"GROUP#{GROUP_A}", "MEMBER#riya") not in world.keys()


def test_the_deleted_account_check_reads_consistently(world, monkeypatch):
    calls = []
    real = world.client.get_item

    def spy(**kwargs):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(world.client, "get_item", spy)
    run(world.service.accounts.is_deleted("anyone"))

    assert calls[0]["ConsistentRead"] is True


def test_two_overlapping_deletes_leave_nothing_behind(classroom):
    """Both run at once over the same owned groups. A run may lose a
    transaction to the other (503, retried); neither can leave data behind."""
    world = classroom
    world.add_cognito_user("teacher-username")

    async def both():
        return await asyncio.gather(
            world.service.delete_account("teacher", "teacher-username"),
            world.service.delete_account("teacher", "teacher-username"),
            return_exceptions=True,
        )

    outcomes = run(both())
    for outcome in outcomes:
        assert outcome is None or isinstance(outcome, RepositoryUnavailable), outcome
    if all(isinstance(outcome, RepositoryUnavailable) for outcome in outcomes):
        run(world.service.delete_account("teacher", "teacher-username"))

    remaining = world.keys()
    assert user_keys(world, "teacher") == set()
    assert not any(pk.startswith(("GROUP#", "JOINCODE#")) for pk, _ in remaining)
    for student in ("riya", "aman"):
        assert not any(
            sk.startswith(("MEMBEROF#", "DONE#")) for _, sk in user_keys(world, student)
        )
    assert not world.cognito_user_exists("teacher-username")
