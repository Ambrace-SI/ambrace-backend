"""PATCH /me: the real API, service and repository over moto.

The point is what is NOT changed: the app may hold an old copy of the profile,
and another save may land between this one's read and its write.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.api.deps import get_profile_service
from app.core.auth import get_current_user
from app.db.account_fence import deleted_account_key
from app.db.profile_repository import ProfileRepository, UserProfile
from app.main import app
from app.schemas.profile import ProfileChangeRequest, ProfileUpdateRequest
from app.services.profile_service import ProfileService

TABLE = "test-sessions"
STUDENT = {
    "name": "Asha Rao",
    "phone_number": "+919876543210",
    "class_level": 9,
    "board": "CBSE",
    "school_name": "Hill View School",
    "school_address": "12 Lake Road, Pune",
    "preferred_language": "en",
    "subject_ids": ["mathematics"],
    "consent_version": "2026-12",
}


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


def save(api, **changes):
    response = api.put("/api/v1/me", json={**STUDENT, **changes})
    assert response.status_code == 200
    return response.json()["profile"]


def change(api, **changes):
    return api.patch("/api/v1/me", json=changes)


def current(api):
    return api.get("/api/v1/me").json()["profile"]


@pytest.mark.parametrize(
    "sent,stored",
    [
        ({"phone_number": "91234 56780"}, {"phone_number": "+919123456780"}),
        ({"preferred_language": "hi"}, {"preferred_language": "hi"}),
        (
            {"subject_ids": ["science"], "expected_class_level": 9},
            {"subject_ids": ["science"]},
        ),
        ({"subject_ids": [], "expected_class_level": 9}, {"subject_ids": []}),
    ],
)
def test_only_the_detail_sent_changes(api, sent, stored):
    before = save(api)

    response = change(api, **sent)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    after = response.json()["profile"]
    assert after["updated_at"] > before["updated_at"]
    assert after == {**before, **stored, "updated_at": after["updated_at"]}
    assert current(api) == after


@pytest.mark.parametrize("times,status", [(1, 200), (3, 200), (4, 503)])
def test_a_save_that_lands_between_the_read_and_the_write_is_kept(
    api, service, times, status
):
    """The class moves on while the language is being changed, once or often."""
    save(api)
    write, left = service.repository._update, times

    async def overtaken(user_id, update):
        nonlocal left
        if left and ":read" in update["ExpressionAttributeValues"]:
            left -= 1
            newer = {**STUDENT, "class_level": 10, "name": f"Asha {left}"}
            newer.pop("consent_version")
            await service.repository.save(user_id, UserProfile(**newer))
        return await write(user_id, update)

    service.repository._update = overtaken

    assert change(api, preferred_language="hi").status_code == status
    after = current(api)
    assert (after["class_level"], after["name"]) == (10, "Asha 0")
    assert after["preferred_language"] == ("hi" if status == 200 else "en")


def test_consent_given_during_a_change_is_kept(api, service):
    save(api, consent_version=None)
    write = service.repository._update

    async def agree_then_write(user_id, update):
        service.repository._update = write
        await service.accept_consent("owner", "student", "2026-12")
        return await write(user_id, update)

    service.repository._update = agree_then_write
    changed = asyncio.run(
        service.change_profile("owner", ProfileChangeRequest(preferred_language="hi"))
    ).profile

    assert changed.preferred_language == "hi"
    assert changed.consent_at is not None


@pytest.mark.parametrize("stale", [["mathematics"], ["physics"], []])
def test_subjects_picked_for_an_earlier_class_are_refused(api, stale):
    """Class 12 offers these too, so only the class can tell they are old."""
    save(api, class_level=12, subject_ids=["chemistry"])

    response = change(api, subject_ids=stale, expected_class_level=11)

    assert response.status_code == 409
    assert "class has changed" in response.json()["detail"]
    assert current(api)["subject_ids"] == ["chemistry"]


def before_the_write(service, do):
    """Run `do` once, after the next save has read and before it writes."""
    write = service.repository._update

    async def overtaken(user_id, update):
        service.repository._update = write
        await do()
        return await write(user_id, update)

    service.repository._update = overtaken


def test_the_class_is_checked_again_when_the_write_is_done_again(api, service):
    save(api, class_level=11, subject_ids=[])
    twelve = {**STUDENT, "class_level": 12, "subject_ids": ["chemistry"]}
    before_the_write(
        service,
        lambda: service.save_profile("owner", ProfileUpdateRequest(**twelve)),
    )

    response = change(api, subject_ids=["physics"], expected_class_level=11)

    assert response.status_code == 409
    assert (current(api)["class_level"], current(api)["subject_ids"]) == (
        12,
        ["chemistry"],
    )


def whole(**changes):
    """What Settings sends for another row: no language and no subjects."""
    left_out = ("preferred_language", "subject_ids", "consent_version")
    kept = {k: v for k, v in STUDENT.items() if k not in left_out}
    return {**kept, **changes}


def test_a_whole_save_keeps_a_detail_changed_after_it_read_the_profile(api, service):
    save(api)
    detail = ProfileChangeRequest(
        preferred_language="hi", subject_ids=["science"], expected_class_level=9
    )
    before_the_write(service, lambda: service.change_profile("owner", detail))

    response = api.put("/api/v1/me", json=whole(school_name="New School"))

    after = response.json()["profile"]
    assert after["school_name"] == "New School"
    assert (after["preferred_language"], after["subject_ids"]) == ("hi", ["science"])


def test_a_whole_save_cannot_switch_an_account_past_the_group_check(api, service):
    """A teacher's save, checked as one, must not undo a switch to student."""
    teacher = {
        "name": "Asha Rao",
        "phone_number": "+919876543210",
        "account_type": "teacher",
    }
    assert api.put("/api/v1/me", json=teacher).status_code == 200
    student = ProfileUpdateRequest(**STUDENT)
    before_the_write(service, lambda: service.save_profile("owner", student))

    assert api.put("/api/v1/me", json=teacher).status_code == 409
    assert current(api)["account_type"] == "student"


def test_a_whole_save_during_the_deletion_does_not_bring_the_profile_back(
    api, service, dynamodb
):
    save(api)

    async def delete():
        dynamodb.put_item(TableName=TABLE, Item=deleted_account_key("owner"))
        dynamodb.delete_item(TableName=TABLE, Key=ProfileRepository._key("owner"))

    before_the_write(service, delete)

    assert api.put("/api/v1/me", json=whole()).status_code == 401
    assert current(api) is None


def test_a_teacher_has_no_subjects_but_can_change_their_number(api):
    teacher = {
        "name": "Asha Rao",
        "phone_number": "+919876543210",
        "account_type": "teacher",
    }
    assert api.put("/api/v1/me", json=teacher).status_code == 200

    subjects = change(api, subject_ids=["science"], expected_class_level=9)
    assert subjects.status_code == 409
    after = change(api, phone_number="+919123456780").json()["profile"]
    assert after["phone_number"] == "+919123456780"
    assert after["account_type"] == "teacher"


def test_an_account_from_before_phone_numbers_can_add_one(api, service):
    old = UserProfile(name="Asha Rao", class_level=9)
    asyncio.run(service.repository.save("owner", old))

    after = change(api, phone_number="+919876543210").json()["profile"]

    assert after["phone_number"] == "+919876543210"
    assert (after["name"], after["class_level"]) == ("Asha Rao", 9)


def test_there_is_nothing_to_change_before_onboarding(api, dynamodb):
    assert change(api, preferred_language="hi").status_code == 409
    assert dynamodb.scan(TableName=TABLE)["Items"] == []


def test_a_change_after_the_account_was_deleted_is_refused(api, dynamodb):
    save(api)
    dynamodb.put_item(TableName=TABLE, Item=deleted_account_key("owner"))

    assert change(api, preferred_language="hi").status_code == 401
    assert current(api)["preferred_language"] == "en"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"phone_number": None},
        {"phone_number": "12345"},
        {"preferred_language": "fr"},
        {"preferred_language": "hi", "subject_ids": None},
        {"subject_ids": ["science", "science"], "expected_class_level": 9},
        {
            "subject_ids": [f"subject-{n}" for n in range(13)],
            "expected_class_level": 9,
        },
        # Subjects without their class, even none, and a class without subjects.
        {"subject_ids": ["science"]},
        {"subject_ids": []},
        {"preferred_language": "hi", "expected_class_level": 9},
        # These bring other details with them, or belong to the server.
        {"class_level": 10},
        {"account_type": "teacher"},
        {"consent_at": "2026-01-01T00:00:00Z"},
    ],
)
def test_anything_else_is_refused_and_changes_nothing(api, body):
    before = save(api)

    assert change(api, **body).status_code == 422
    assert current(api) == before


def test_changing_requires_authentication():
    assert change(TestClient(app), preferred_language="hi").status_code == 401
