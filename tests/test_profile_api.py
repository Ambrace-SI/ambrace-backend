import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_profile_service
from app.core.auth import get_current_user
from app.db.profile_repository import UserProfile
from app.db.session_repository import RepositoryUnavailable
from app.main import app
from app.services.profile_service import ProfileService

NOW = datetime.datetime(2026, 11, 21, 10, 30, tzinfo=datetime.UTC)
PHONE = "+919876543210"
VALID = {
    "name": "Asha Rao",
    "phone_number": PHONE,
    "class_level": 9,
    "board": "CBSE",
    "school_name": "Hill View School",
    "school_address": "12 Lake Road, Pune",
}


def stored(**changes):
    return UserProfile(**{**VALID, "created_at": NOW, "updated_at": NOW, **changes})


@pytest.fixture
def repository():
    """The real service over a fake repository, signed in as `owner`."""
    repository = SimpleNamespace(get=AsyncMock(return_value=None), save=AsyncMock())
    # No groups unless a test says otherwise.
    repository.groups = SimpleNamespace(
        list_owned_group_ids=AsyncMock(return_value=[]),
        # Every listed group still exists unless a test says otherwise.
        get_groups=AsyncMock(side_effect=lambda ids: list(ids)),
        list_memberships=AsyncMock(return_value=[]),
        update_owner_details=AsyncMock(),
        update_member_details=AsyncMock(),
    )
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner"
    )
    app.dependency_overrides[get_profile_service] = lambda: ProfileService(
        repository, repository.groups
    )
    yield repository
    app.dependency_overrides.clear()


@pytest.mark.parametrize("method", ["get", "put"])
def test_profile_requires_authentication_before_touching_storage(method):
    response = TestClient(app).request(method, "/api/v1/me", json=VALID)

    assert response.status_code == 401


def test_new_user_has_no_profile_and_onboarding_is_pending(repository):
    repository.get.return_value = None

    response = TestClient(app).get("/api/v1/me")

    assert response.status_code == 200
    assert response.json() == {
        "user_id": "owner",
        "onboarding_complete": False,
        "profile": None,
        "curriculum": None,
    }
    repository.get.assert_awaited_once_with("owner")


def test_existing_profile_is_returned_and_onboarding_is_complete(repository):
    repository.get.return_value = stored()

    response = TestClient(app).get("/api/v1/me")

    assert response.status_code == 200
    body = response.json()
    body.pop("curriculum")
    assert body == {
        "user_id": "owner",
        "onboarding_complete": True,
        "profile": {
            **VALID,
            "account_type": "student",
            "preferred_language": "en",
            "subject_ids": [],
            "consent_version": None,
            "consent_at": None,
            "created_at": "2026-11-21T10:30:00Z",
            "updated_at": "2026-11-21T10:30:00Z",
        },
    }


def test_saving_a_profile_uses_the_token_identity_and_completes_onboarding(repository):
    repository.save.return_value = stored()

    response = TestClient(app).put("/api/v1/me", json=VALID)

    assert response.status_code == 200
    assert response.json()["onboarding_complete"] is True
    assert response.json()["profile"]["name"] == "Asha Rao"
    user_id, saved = repository.save.await_args.args
    assert user_id == "owner"
    assert saved.model_dump(exclude={"created_at", "updated_at"}) == {
        **VALID,
        "account_type": "student",
        "preferred_language": "en",
        "subject_ids": [],
        "consent_version": None,
        "consent_at": None,
    }


def test_school_details_are_optional_and_blank_text_means_absent(repository):
    repository.save.return_value = stored(school_name=None, school_address=None)

    for body in (
        {"name": "Asha Rao", "phone_number": PHONE, "class_level": 9, "board": "CBSE"},
        {**VALID, "school_name": "   ", "school_address": ""},
    ):
        assert TestClient(app).put("/api/v1/me", json=body).status_code == 200
        saved = repository.save.await_args.args[1]
        assert saved.school_name is None
        assert saved.school_address is None


def test_only_name_and_class_are_needed_to_complete_onboarding(repository):
    repository.save.return_value = stored(
        board=None, school_name=None, school_address=None
    )

    response = TestClient(app).put(
        "/api/v1/me", json={"name": "Asha Rao", "phone_number": PHONE, "class_level": 9}
    )

    assert response.status_code == 200
    assert response.json()["onboarding_complete"] is True
    assert response.json()["profile"]["board"] is None
    assert repository.save.await_args.args[1].board is None


def test_an_explicit_null_board_means_not_chosen(repository):
    repository.save.return_value = stored(board=None)

    response = TestClient(app).put("/api/v1/me", json={**VALID, "board": None})

    assert response.status_code == 200
    assert repository.save.await_args.args[1].board is None


def test_name_is_trimmed(repository):
    repository.save.return_value = stored()

    TestClient(app).put("/api/v1/me", json={**VALID, "name": "  Asha Rao  "})

    assert repository.save.await_args.args[1].name == "Asha Rao"


@pytest.mark.parametrize(
    "change",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 101},
        {"class_level": 4},
        {"class_level": 13},
        {"class_level": "9"},
        {"class_level": 9.5},
        {"board": "Hogwarts"},
        {"board": "cbse"},
        {"school_name": "x" * 151},
        {"school_address": "x" * 301},
        {"preferred_language": "ta"},
        {"preferred_language": "English"},
        # Identity and timestamps come from the server, never from the client.
        {"user_id": "someone-else"},
        {"created_at": "2000-01-01T00:00:00Z"},
        {"onboarding_complete": True},
    ],
)
def test_invalid_or_unexpected_fields_are_rejected(repository, change):
    response = TestClient(app).put("/api/v1/me", json={**VALID, **change})

    assert response.status_code == 422
    repository.save.assert_not_awaited()


@pytest.mark.parametrize("missing", ["name", "phone_number", "class_level"])
def test_required_fields_cannot_be_omitted(repository, missing):
    body = {key: value for key, value in VALID.items() if key != missing}

    assert TestClient(app).put("/api/v1/me", json=body).status_code == 422
    repository.save.assert_not_awaited()


@pytest.mark.parametrize("method", ["get", "put"])
def test_storage_outage_is_a_retryable_503_without_details(repository, method, caplog):
    error = RepositoryUnavailable("private-data")
    repository.get.side_effect = error
    repository.save.side_effect = error

    response = TestClient(app).request(method, "/api/v1/me", json=VALID)

    assert response.status_code == 503
    assert "private-data" not in response.text + caplog.text


@pytest.mark.parametrize("method", ["get", "put"])
def test_unexpected_failure_is_a_500_that_leaks_no_profile_data(
    repository, method, caplog
):
    error = RuntimeError("Asha Rao lives at 12 Lake Road")
    repository.get.side_effect = error
    repository.save.side_effect = error

    response = TestClient(app, raise_server_exceptions=False).request(
        method, "/api/v1/me", json=VALID
    )

    assert response.status_code == 500
    assert "Lake Road" not in response.text + caplog.text


def test_profile_text_is_never_logged(repository, caplog):
    repository.save.return_value = stored()
    repository.get.return_value = stored()
    caplog.set_level("DEBUG")

    TestClient(app).put("/api/v1/me", json=VALID)
    TestClient(app).get("/api/v1/me")

    for private in ("Asha Rao", "Hill View School", "Lake Road", "98765"):
        assert private not in caplog.text


@pytest.mark.parametrize("method", ["get", "put"])
def test_personal_data_responses_are_never_cached(repository, method):
    repository.get.return_value = stored()
    repository.save.return_value = stored()

    response = TestClient(app).request(method, "/api/v1/me", json=VALID)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "change",
    [
        {"name": "Asha\nRao"},
        {"name": "Asha\x00Rao"},
        {"name": "Asha‮Rao"},
        {"school_name": "Hill\tView"},
        {"school_address": "12 Lake Road\x1b[31m"},
    ],
)
def test_control_characters_are_rejected(repository, change):
    response = TestClient(app).put("/api/v1/me", json={**VALID, **change})

    assert response.status_code == 422
    repository.save.assert_not_awaited()


def test_names_in_indian_scripts_and_multi_line_addresses_are_accepted(repository):
    repository.save.return_value = stored()
    body = {
        **VALID,
        "name": "आशा राव",
        "school_name": "கேந்திரிய வித்யாலயா",
        "school_address": "12 Lake Road\nPune 411001",
    }

    assert TestClient(app).put("/api/v1/me", json=body).status_code == 200
    saved = repository.save.await_args.args[1]
    assert saved.name == "आशा राव"
    assert saved.school_address == "12 Lake Road\nPune 411001"


def test_a_field_added_to_storage_is_not_published_until_the_api_declares_it(
    repository,
):
    class StoredWithInternalField(UserProfile):
        internal_note: str = "staff only"

    repository.get.return_value = StoredWithInternalField(
        **VALID, created_at=NOW, updated_at=NOW
    )

    profile = TestClient(app).get("/api/v1/me").json()["profile"]

    assert "internal_note" not in profile
    assert profile["name"] == "Asha Rao"


EDUCATOR = {
    "name": "Meera Sharma",
    "phone_number": PHONE,
    "account_type": "teacher",
}


def test_an_educator_completes_onboarding_with_a_name_and_kind_only(repository):
    repository.save.return_value = stored(
        **EDUCATOR, class_level=None, board=None, school_name=None, school_address=None
    )

    response = TestClient(app).put("/api/v1/me", json=EDUCATOR)

    assert response.status_code == 200
    assert response.json()["onboarding_complete"] is True
    assert response.json()["profile"]["account_type"] == "teacher"
    assert response.json()["profile"]["class_level"] is None
    saved = repository.save.await_args.args[1]
    assert (saved.account_type, saved.class_level) == ("teacher", None)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "Asha Rao"},  # a student without a class
        {**VALID, "account_type": "teacher"},  # a teacher with a personal class
        {**VALID, "account_type": "educator"},
        {**EDUCATOR, "class_level": 9},  # an educator with a personal class
        {**EDUCATOR, "account_type": "principal"},
        {**VALID, "account_type": "admin"},
        {**EDUCATOR, "educator_kind": "teacher"},  # the old two-field shape
        {**EDUCATOR, "account_type": "parent"},  # stored ones load; none are new
    ],
)
def test_profile_fields_must_fit_the_account_type(repository, body):
    response = TestClient(app).put("/api/v1/me", json=body)

    assert response.status_code == 422
    repository.save.assert_not_awaited()


TEACHER = stored(**EDUCATOR, class_level=None)


@pytest.mark.parametrize(
    "existing,body,saved",
    [
        (stored(), EDUCATOR, TEACHER),
        (TEACHER, VALID, stored()),
    ],
)
def test_the_account_type_can_be_changed_when_nothing_depends_on_it(
    repository, existing, body, saved
):
    repository.get.return_value = existing
    repository.save.return_value = saved

    response = TestClient(app).put("/api/v1/me", json=body)

    assert response.status_code == 200
    assert response.json()["profile"]["account_type"] == saved.account_type


def test_a_student_in_a_group_must_leave_before_becoming_a_teacher(repository):
    repository.get.return_value = stored()
    repository.groups.list_memberships.return_value = [object()]

    response = TestClient(app).put("/api/v1/me", json=EDUCATOR)

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Leave your groups before switching to a teacher account."
    )
    repository.save.assert_not_awaited()


def test_a_teacher_with_groups_must_delete_them_before_becoming_a_student(
    repository,
):
    repository.get.return_value = TEACHER
    repository.groups.list_owned_group_ids.return_value = ["g1"]

    response = TestClient(app).put("/api/v1/me", json=VALID)

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Delete your groups before switching to a student account."
    )
    repository.save.assert_not_awaited()


def test_a_stored_parent_with_groups_becomes_a_teacher_and_students_see_it(
    repository,
):
    repository.get.return_value = stored(
        **{**EDUCATOR, "account_type": "parent"}, class_level=None
    )
    repository.save.return_value = TEACHER
    repository.groups.list_owned_group_ids.return_value = ["g1", "g2"]

    response = TestClient(app).put("/api/v1/me", json=EDUCATOR)

    assert response.status_code == 200
    updated = repository.groups.update_owner_details.await_args_list
    assert [call.args for call in updated] == [
        ("g1", "owner", "Meera Sharma", "teacher"),
        ("g2", "owner", "Meera Sharma", "teacher"),
    ]


def test_a_student_who_renames_is_renamed_in_their_groups(repository):
    from app.db.group_repository import Membership

    repository.get.return_value = stored()
    repository.save.return_value = stored(name="Asha R", class_level=10)
    repository.groups.list_memberships.return_value = [
        Membership(group_id="g1", joined_at=NOW)
    ]

    response = TestClient(app).put(
        "/api/v1/me", json={**VALID, "name": "Asha R", "class_level": 10}
    )

    assert response.status_code == 200
    repository.groups.update_member_details.assert_awaited_once_with(
        "g1", "owner", "Asha R", 10
    )


@pytest.mark.parametrize("account_type", ["teacher", "parent"])
def test_a_teacher_or_parent_can_create_groups_a_student_cannot(account_type):
    from app.db.profile_repository import is_educator

    assert is_educator(account_type) is True
    assert is_educator("student") is False


def test_an_existing_user_can_still_edit_their_profile(repository):
    repository.get.return_value = stored()
    repository.save.return_value = stored(name="Asha R")

    response = TestClient(app).put("/api/v1/me", json={**VALID, "name": "Asha R"})

    assert response.status_code == 200


@pytest.mark.parametrize(
    "typed,e164",
    [
        ("9876543210", PHONE),
        ("98765 43210", PHONE),
        ("098765-43210", PHONE),
        ("+91 98765 43210", PHONE),
        ("+44 7400 123456", "+447400123456"),
        ("+1 (650) 253-0000", "+16502530000"),
    ],
)
def test_the_phone_number_is_stored_in_international_form(repository, typed, e164):
    repository.save.return_value = stored(phone_number=e164)

    response = TestClient(app).put("/api/v1/me", json={**VALID, "phone_number": typed})

    assert response.status_code == 200
    assert repository.save.await_args.args[1].phone_number == e164


@pytest.mark.parametrize(
    "phone_number",
    [
        None,
        "",
        "12345",
        "1234567890",
        "+91 12345 67890",
        "+0123456789",
        "98765abcde",
        9876543210,
    ],
)
def test_a_missing_or_malformed_phone_number_is_rejected(repository, phone_number):
    response = TestClient(app).put(
        "/api/v1/me", json={**VALID, "phone_number": phone_number}
    )

    assert response.status_code == 422
    repository.save.assert_not_awaited()


def test_a_profile_saved_before_phone_numbers_still_loads(repository):
    repository.get.return_value = stored(phone_number=None)

    response = TestClient(app).get("/api/v1/me")

    assert response.status_code == 200
    assert response.json()["onboarding_complete"] is True
    assert response.json()["profile"]["phone_number"] is None


# --- Preferred language (AMBRACE-123) ---------------------------------------


@pytest.mark.parametrize("language", ["en", "hi", "hinglish"])
def test_the_preferred_language_is_saved_and_published(repository, language):
    repository.save.return_value = stored(preferred_language=language)

    response = TestClient(app).put(
        "/api/v1/me", json={**VALID, "preferred_language": language}
    )

    assert response.status_code == 200
    assert repository.save.await_args.args[1].preferred_language == language
    assert response.json()["profile"]["preferred_language"] == language


@pytest.mark.parametrize("body", [VALID, {**VALID, "preferred_language": None}])
def test_a_save_without_a_language_keeps_the_saved_one(repository, body):
    """The webapp does not send a language; editing a profile there must not
    reset the one chosen in the mobile app."""
    repository.get.return_value = stored(preferred_language="hinglish")
    repository.save.return_value = stored(preferred_language="hinglish")

    assert TestClient(app).put("/api/v1/me", json=body).status_code == 200
    assert repository.save.await_args.args[1].preferred_language == "hinglish"


def test_a_new_profile_without_a_language_speaks_english(repository):
    repository.save.return_value = stored()

    TestClient(app).put("/api/v1/me", json=VALID)

    assert repository.save.await_args.args[1].preferred_language == "en"


def test_a_profile_saved_before_languages_loads_as_english(repository):
    legacy = UserProfile.model_validate_json(
        stored().model_dump_json(exclude={"preferred_language"})
    )
    repository.get.return_value = legacy

    response = TestClient(app).get("/api/v1/me")

    assert response.json()["profile"]["preferred_language"] == "en"


# ------------------------------------------------------- consent (AMBRACE-100)

CONSENTED = {"consent_version": "2026-12", "consent_at": NOW}


def test_ticking_the_consent_box_records_the_wording_and_the_server_time(repository):
    repository.save.return_value = stored(**CONSENTED)
    before = datetime.datetime.now(datetime.UTC)

    response = TestClient(app).put(
        "/api/v1/me", json={**VALID, "consent_version": "2026-12"}
    )

    saved = repository.save.await_args.args[1]
    assert saved.consent_version == "2026-12"
    assert before <= saved.consent_at <= datetime.datetime.now(datetime.UTC)
    assert response.json()["profile"]["consent_version"] == "2026-12"
    assert response.json()["profile"]["consent_at"] == "2026-11-21T10:30:00Z"


@pytest.mark.parametrize("again", [{}, {"consent_version": "2026-12"}])
def test_a_later_save_keeps_the_first_consent(repository, again):
    repository.get.return_value = stored(**CONSENTED)
    repository.save.return_value = stored(**CONSENTED)

    TestClient(app).put("/api/v1/me", json={**VALID, **again})

    saved = repository.save.await_args.args[1]
    assert (saved.consent_version, saved.consent_at) == ("2026-12", NOW)


def test_switching_sides_clears_the_consent_so_it_is_asked_again(repository):
    repository.get.return_value = stored(**CONSENTED)
    repository.save.return_value = stored()

    response = TestClient(app).put(
        "/api/v1/me",
        json={"name": "Asha Rao", "phone_number": PHONE, "account_type": "teacher"},
    )

    assert response.status_code == 200
    saved = repository.save.await_args.args[1]
    assert (saved.consent_version, saved.consent_at) == (None, None)


@pytest.mark.parametrize(
    "body", [{"consent_version": "1999-01"}, {"consent_at": "2026-01-01T00:00:00Z"}]
)
def test_a_client_cannot_invent_a_wording_or_the_time(repository, body):
    response = TestClient(app).put("/api/v1/me", json={**VALID, **body})

    assert response.status_code == 422
    repository.save.assert_not_awaited()


# ---------------------------------------------------------------- my subjects


def save(body):
    return TestClient(app).put("/api/v1/me", json=body)


def test_subjects_are_saved_and_published(repository):
    repository.save.return_value = stored(subject_ids=["science", "mathematics"])

    response = save({**VALID, "subject_ids": ["science", "mathematics"]})

    assert response.status_code == 200
    assert repository.save.await_args.args[1].subject_ids == ["science", "mathematics"]
    assert response.json()["profile"]["subject_ids"] == ["science", "mathematics"]


def test_a_save_without_subjects_keeps_the_saved_ones(repository):
    """A released app does not send the field; it must not wipe the list."""
    repository.get.return_value = stored(subject_ids=["science"])
    repository.save.return_value = stored(subject_ids=["science"])

    assert save(VALID).status_code == 200
    assert repository.save.await_args.args[1].subject_ids == ["science"]


def test_an_empty_list_clears_the_subjects(repository):
    repository.get.return_value = stored(subject_ids=["science"])
    repository.save.return_value = stored()

    assert save({**VALID, "subject_ids": []}).status_code == 200
    assert repository.save.await_args.args[1].subject_ids == []


@pytest.mark.parametrize(
    "sent,kept", [({}, []), ({"subject_ids": ["physics"]}, ["physics"])]
)
def test_changing_class_clears_subjects_unless_new_ones_are_sent(
    repository, sent, kept
):
    """Subject IDs belong to a class: class 9 picks mean nothing in class 11."""
    repository.get.return_value = stored(subject_ids=["science"])
    repository.save.return_value = stored()

    assert save({**VALID, "class_level": 11, **sent}).status_code == 200
    assert repository.save.await_args.args[1].subject_ids == kept


@pytest.mark.parametrize(
    "subject_ids",
    [
        [f"subject-{n}" for n in range(13)],
        ["Science"],
        ["science", "science"],
        ["../secrets"],
        "science",
    ],
)
def test_too_many_repeated_or_malformed_subjects_are_refused(repository, subject_ids):
    assert save({**VALID, "subject_ids": subject_ids}).status_code == 422
    repository.save.assert_not_awaited()


def test_a_subject_the_catalog_does_not_have_is_still_saved(repository):
    """Only the shape is checked: the apps ignore IDs the catalog lacks."""
    repository.save.return_value = stored(subject_ids=["retired-subject"])

    assert save({**VALID, "subject_ids": ["retired-subject"]}).status_code == 200


def test_a_teacher_cannot_have_subjects(repository):
    assert save({**EDUCATOR, "subject_ids": ["science"]}).status_code == 422


def test_me_carries_the_class_subjects_and_the_catalog_version(repository):
    from app.curriculum import catalog

    repository.get.return_value = stored(subject_ids=["science"])

    curriculum = TestClient(app).get("/api/v1/me").json()["curriculum"]

    assert curriculum["catalog_version"] == catalog.manifest().catalog_version
    subjects = {s["id"]: s for s in curriculum["subjects"]}
    assert subjects["science"] == {"id": "science", "name": "Science", "streams": []}
    # The examiner cannot speak Sanskrit, and this subject has no chapters yet.
    assert "sanskrit" not in subjects
    assert "interdisciplinary-area" not in subjects


def test_a_teacher_gets_no_curriculum(repository):
    repository.get.return_value = UserProfile(
        **EDUCATOR, created_at=NOW, updated_at=NOW
    )

    assert TestClient(app).get("/api/v1/me").json()["curriculum"] is None


def test_a_profile_saved_before_subjects_loads_with_none(repository):
    repository.get.return_value = UserProfile.model_validate_json(
        stored().model_dump_json(exclude={"subject_ids"})
    )

    assert TestClient(app).get("/api/v1/me").json()["profile"]["subject_ids"] == []
