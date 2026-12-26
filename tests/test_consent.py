"""Consent (AMBRACE-100): the real API, service and repository over moto.

What matters here is what survives when two devices, or two overlapping
requests, write the same profile, so nothing below the API is faked.
"""

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.api.deps import get_profile_service
from app.core.auth import get_current_user
from app.db.account_fence import deleted_account_key
from app.db.profile_repository import ProfileRepository
from app.main import app
from app.schemas.profile import ProfileUpdateRequest
from app.services.profile_service import ProfileService

TABLE = "test-sessions"
STUDENT = {"name": "Asha Rao", "phone_number": "+919876543210", "class_level": 9}
TEACHER = {
    "name": "Asha Rao",
    "phone_number": "+919876543210",
    "account_type": "teacher",
}
TICKED = {"consent_version": "2026-12"}


@pytest.fixture
def dynamodb():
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
            BillingMode="PAY_PER_REQUEST",
        )
        yield client
        client.close()


@pytest.fixture
def service(dynamodb):
    groups = SimpleNamespace(
        list_owned_group_ids=AsyncMock(return_value=[]),
        get_groups=AsyncMock(return_value=[]),
        list_memberships=AsyncMock(return_value=[]),
    )
    return ProfileService(ProfileRepository(dynamodb, TABLE), groups)


@pytest.fixture
def api(service):
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner"
    )
    app.dependency_overrides[get_profile_service] = lambda: service
    yield TestClient(app)
    app.dependency_overrides.clear()


def save(api, body):
    response = api.put("/api/v1/me", json=body)
    assert response.status_code == 200
    return response.json()["profile"]


def agree(api, account_type="student", **changes):
    return api.post(
        "/api/v1/me/consent",
        json={"account_type": account_type, **TICKED, **changes},
    )


def current(api):
    return api.get("/api/v1/me").json()["profile"]


def test_onboarding_saves_consent_with_the_profile_at_the_server_time(api):
    before = datetime.datetime.now(datetime.UTC)

    profile = save(api, {**STUDENT, **TICKED})

    assert profile["consent_version"] == "2026-12"
    consent_at = datetime.datetime.fromisoformat(profile["consent_at"])
    assert before <= consent_at <= datetime.datetime.now(datetime.UTC)


def test_a_profile_saved_without_the_box_has_no_consent(api):
    profile = save(api, STUDENT)

    assert (profile["consent_version"], profile["consent_at"]) == (None, None)


def test_accepting_changes_nothing_but_the_consent(api):
    """The app that accepts may hold an old copy of the profile."""
    save(api, STUDENT)
    newer = save(
        api,
        {
            **STUDENT,
            "class_level": 10,
            "phone_number": "+919123456780",
            "school_name": "Hill View School",
            "preferred_language": "hi",
        },
    )

    response = agree(api)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    accepted = response.json()["profile"]
    assert accepted["consent_at"] is not None
    assert accepted == {
        **newer,
        "consent_version": "2026-12",
        "consent_at": accepted["consent_at"],
    }


def test_a_profile_save_that_overlaps_the_acceptance_keeps_it(api, service):
    """The edit read the profile before the consent, and is written after it."""
    save(api, STUDENT)
    write = service.repository._update

    async def accept_then_write(*args, **kwargs):
        service.repository._update = write
        await service.accept_consent("owner", "student", "2026-12")
        return await write(*args, **kwargs)

    service.repository._update = accept_then_write
    edit = ProfileUpdateRequest(**{**STUDENT, "name": "Asha R"})
    saved = asyncio.run(service.save_profile("owner", edit)).profile

    assert saved.name == "Asha R"
    assert saved.consent_at is not None
    assert current(api)["consent_at"] is not None


def test_later_saves_and_repeated_acceptance_keep_the_first_time(api):
    save(api, STUDENT)
    first = agree(api).json()["profile"]["consent_at"]

    assert agree(api).json()["profile"]["consent_at"] == first
    assert save(api, {**STUDENT, "name": "Asha R"})["consent_at"] == first
    assert save(api, {**STUDENT, **TICKED})["consent_at"] == first


def test_each_side_has_its_own_consent(api):
    student_at = save(api, {**STUDENT, **TICKED})["consent_at"]

    # A teacher's sentence is different, so it has to be agreed to as well.
    assert save(api, TEACHER)["consent_at"] is None
    teacher_at = agree(api, "teacher").json()["profile"]["consent_at"]
    assert teacher_at not in (None, student_at)

    # Going back, what the student agreed to still stands.
    assert save(api, STUDENT)["consent_at"] == student_at


def test_an_old_prompt_cannot_agree_for_or_switch_back_the_other_side(api):
    save(api, STUDENT)
    save(api, TEACHER)

    response = agree(api, "student")

    assert response.status_code == 409
    profile = current(api)
    assert profile["account_type"] == "teacher"
    assert profile["consent_at"] is None


def test_there_is_nothing_to_consent_to_before_onboarding(api, dynamodb):
    assert agree(api).status_code == 409
    assert dynamodb.scan(TableName=TABLE)["Items"] == []


def test_accepting_after_the_account_was_deleted_is_refused(api, dynamodb):
    save(api, STUDENT)
    dynamodb.put_item(TableName=TABLE, Item=deleted_account_key("owner"))

    assert agree(api).status_code == 401
    assert current(api)["consent_at"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"consent_version": "1999-01"},
        {"consent_version": None},
        {"account_type": "parent"},
        {"consent_at": "2026-01-01T00:00:00Z"},
        {"name": "Someone Else"},
    ],
)
def test_only_a_known_wording_and_side_are_accepted(api, body):
    save(api, STUDENT)

    assert agree(api, **body).status_code == 422
    assert current(api)["consent_at"] is None


@pytest.mark.parametrize(
    "body", [{"consent_version": "1999-01"}, {"consent_at": "2026-01-01T00:00:00Z"}]
)
def test_a_profile_save_cannot_invent_a_wording_or_the_time(api, body):
    assert api.put("/api/v1/me", json={**STUDENT, **body}).status_code == 422
    assert current(api) is None


def test_accepting_requires_authentication():
    assert agree(TestClient(app)).status_code == 401
