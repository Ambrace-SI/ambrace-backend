"""POST /api/v1/auth/google: which Cognito user a Google account signs in as.

The real service and endpoint run over an in-memory user directory that keeps
Cognito's rules that matter here: one user per email address, a Google
account links to one user only, and one that has its own user cannot be
linked at all. Every call yields first, so two sign-ins really interleave.

These are mocked tests: no call here reaches Cognito or Google. The directory
itself is tested over moto further down.
"""

import asyncio
import dataclasses
import logging

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from moto import mock_aws

from app.api.deps import get_google_sign_in_service
from app.api.v1.auth import limiter
from app.core.auth.cognito_admin import (
    CognitoUserDirectory,
    DirectoryUser,
    UserDirectoryUnavailable,
)
from app.main import app
from app.services.google_sign_in_service import GoogleSignInService
from tests.google_tokens import EMAIL, SUBJECT, google_token, make_verifier

URL = "/api/v1/auth/google"
OTHER_SUBJECT = "999000111222333444555"
NEW_EMAIL = "asha.rao@gmail.com"


class FakeDirectory:
    def __init__(self):
        self.users: dict[str, DirectoryUser] = {}
        self.emails: dict[str, str] = {}
        # Google accounts with a user of their own (made by a web sign-in).
        self.google_users: set[str] = set()
        self.calls: list[str] = []
        self.fail_on: str | None = None
        # Something another request does just before the named call lands.
        self.meanwhile: dict[str, object] = {}
        # Whether a linked Google account is found by its id, as its own user
        # is. Cognito's documentation does not say; both are covered.
        self.finds_links_by_id = False
        self._next = 0

    async def _called(self, name: str) -> None:
        await asyncio.sleep(0)
        self.calls.append(name)
        if self.fail_on == name:
            raise UserDirectoryUnavailable("InternalErrorException", True)
        happen = self.meanwhile.pop(name, None)
        if happen:
            happen()

    def add(
        self, email=EMAIL, *, status="CONFIRMED", enabled=True, verified=True, google=()
    ):
        self._next += 1
        username = f"user-{self._next}"
        self.users[username] = DirectoryUser(
            username, status, enabled, verified, frozenset(google)
        )
        self.emails[email] = username
        return username

    def change(self, username, **fields):
        self.users[username] = dataclasses.replace(self.users[username], **fields)

    def _linked_to(self, subject):
        return next(
            (u for u in self.users.values() if subject in u.google_subjects), None
        )

    async def google_user(self, subject):
        await self._called("google_user")
        if subject in self.google_users:
            return DirectoryUser(
                f"google_{subject}", "EXTERNAL_PROVIDER", True, True, frozenset()
            )
        return self._linked_to(subject) if self.finds_links_by_id else None

    async def user_with_email(self, email):
        await self._called("user_with_email")
        username = self.emails.get(email)
        return self.users[username] if username else None

    async def create_user(self, email):
        await self._called("create_user")
        if email in self.emails:
            return None
        return self.users[self.add(email, status="FORCE_CHANGE_PASSWORD")]

    async def set_unknown_password(self, username):
        await self._called("set_unknown_password")
        self.change(username, status="CONFIRMED")

    async def link_google(self, username, subject):
        await self._called("link_google")
        if subject in self.google_users or self._linked_to(subject):
            return False
        self.change(
            username, google_subjects=self.users[username].google_subjects | {subject}
        )
        return True


@pytest.fixture
def directory():
    return FakeDirectory()


@pytest.fixture
def service(directory, monkeypatch):
    return GoogleSignInService(make_verifier(monkeypatch), directory)


@pytest.fixture
def client(service):
    app.dependency_overrides[get_google_sign_in_service] = lambda: service
    limiter.reset()
    yield TestClient(app)
    app.dependency_overrides.pop(get_google_sign_in_service, None)


def sign_in(client, **claims):
    return client.post(URL, json={"id_token": google_token(**claims)})


def never_touched(directory):
    """No user was created, changed or linked."""
    return not {"create_user", "set_unknown_password", "link_google"} & set(
        directory.calls
    )


# ------------------------------------------------------ who signs in as whom


def test_a_new_person_gets_a_finished_user_with_google_linked(client, directory):
    response = sign_in(client)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    (user,) = directory.users.values()
    assert response.json() == {"username": user.username}
    assert user == DirectoryUser(
        user.username, "CONFIRMED", True, True, frozenset({SUBJECT})
    )


def test_signing_in_again_reuses_the_same_user_and_changes_nothing(client, directory):
    first = sign_in(client).json()
    directory.calls.clear()
    assert sign_in(client).json() == first
    assert len(directory.users) == 1 and never_touched(directory)


def test_a_web_google_user_keeps_their_own_user(client, directory):
    directory.google_users.add(SUBJECT)
    assert sign_in(client).json() == {"username": f"google_{SUBJECT}"}
    # Found by Google's account id alone: the email is never looked up.
    assert directory.calls == ["google_user"]


def test_a_password_user_with_the_same_verified_email_is_linked(client, directory):
    username = directory.add()
    assert sign_in(client).json() == {"username": username}
    assert directory.users[username].google_subjects == {SUBJECT}
    # Their password is theirs: it is not replaced.
    assert "set_unknown_password" not in directory.calls
    assert len(directory.users) == 1


def test_someone_who_deleted_their_account_starts_again_as_a_new_person(
    client, directory
):
    old = sign_in(client).json()["username"]
    del directory.users[old]
    directory.emails.clear()
    new = sign_in(client).json()["username"]
    assert new != old and directory.users[new].google_subjects == {SUBJECT}


@pytest.mark.parametrize(
    "user",
    [
        # A sign-up whose code was never entered: whoever started it may not
        # own the address, and it must not be deleted either.
        {"status": "UNCONFIRMED", "verified": False},
        {"enabled": False},
        {"status": "FORCE_CHANGE_PASSWORD", "enabled": False},
        {"status": "RESET_REQUIRED"},
        {"status": "FORCE_CHANGE_PASSWORD", "verified": False},
        {"verified": False},
        {"google": [OTHER_SUBJECT]},
        {"status": "EXTERNAL_PROVIDER"},
    ],
    ids=[
        "never confirmed",
        "switched off",
        "switched off before it was finished",
        "waiting for a password reset",
        "made by an admin without a checked address",
        "address never checked",
        "another Google account's",
        "not a password user",
    ],
)
def test_an_account_that_must_not_be_linked_is_left_exactly_as_it_is(
    client, directory, user
):
    username = directory.add(**user)
    before = directory.users[username]
    response = sign_in(client)
    assert response.status_code == 409
    assert "email and password" in response.json()["detail"]
    assert directory.users == {username: before}
    assert never_touched(directory)


def test_a_switched_off_account_stays_refused_even_with_google_linked(
    client, directory
):
    username = directory.add(google=[SUBJECT], enabled=False)
    assert sign_in(client).status_code == 409
    assert directory.users[username].enabled is False


def test_an_address_google_does_not_run_is_never_matched_by_email(client, directory):
    username = directory.add("asha@school.example")
    response = sign_in(client, email="asha@school.example")
    assert response.status_code == 409
    assert directory.users[username].google_subjects == frozenset()
    assert never_touched(directory)


def test_nor_is_a_user_created_for_it(client, directory):
    assert sign_in(client, email="asha@school.example").status_code == 409
    assert directory.users == {}


def test_but_a_link_made_earlier_still_signs_in(client, directory):
    username = directory.add("asha@school.example", google=[SUBJECT])
    response = sign_in(client, email="asha@school.example")
    assert response.json() == {"username": username}


def test_a_workspace_address_is_googles_own(client, directory):
    response = sign_in(client, email="asha@school.example", hd="school.example")
    assert response.status_code == 200
    assert len(directory.users) == 1


# ---------------------------------------- a Google account whose email changed


def test_a_changed_google_address_reaches_the_same_account_when_found_by_id(
    client, directory
):
    directory.finds_links_by_id = True
    username = directory.add(google=[SUBJECT])
    assert sign_in(client, email=NEW_EMAIL).json() == {"username": username}
    assert directory.calls == ["google_user"] and len(directory.users) == 1


def test_a_changed_google_address_never_reaches_someone_elses_account(
    client, directory
):
    # Linked accounts are not found by id here, and the new address belongs
    # to another person: Cognito refuses a second link, so does the answer.
    mine = directory.add(google=[SUBJECT])
    theirs = directory.add(NEW_EMAIL)
    assert sign_in(client, email=NEW_EMAIL).status_code == 409
    assert directory.users[theirs].google_subjects == frozenset()
    assert directory.users[mine].google_subjects == {SUBJECT}


# ------------------------------------------- half-finished and simultaneous


@pytest.mark.parametrize(
    "step", ["google_user", "user_with_email", "create_user", "link_google"]
)
def test_a_cognito_failure_is_a_503_and_the_next_try_finishes_the_job(
    client, directory, step
):
    directory.fail_on = step
    assert sign_in(client).status_code == 503
    directory.fail_on = None
    response = sign_in(client)
    assert response.status_code == 200
    (user,) = directory.users.values()
    assert response.json() == {"username": user.username}
    assert user.status == "CONFIRMED" and user.google_subjects == {SUBJECT}


def test_a_user_created_but_given_no_password_is_finished_not_replaced(
    client, directory
):
    directory.fail_on = "set_unknown_password"
    assert sign_in(client).status_code == 503
    (unfinished,) = directory.users.values()
    assert unfinished.status == "FORCE_CHANGE_PASSWORD"

    directory.fail_on = None
    assert sign_in(client).json() == {"username": unfinished.username}
    (user,) = directory.users.values()
    assert user.status == "CONFIRMED" and user.google_subjects == {SUBJECT}


def test_a_user_given_a_password_but_no_link_is_linked_on_the_next_try(
    client, directory
):
    directory.fail_on = "link_google"
    assert sign_in(client).status_code == 503
    (unlinked,) = directory.users.values()
    assert unlinked.status == "CONFIRMED" and not unlinked.google_subjects

    directory.fail_on = None
    directory.calls.clear()
    assert sign_in(client).json() == {"username": unlinked.username}
    # Now an ordinary confirmed account: its password is not set again.
    assert "set_unknown_password" not in directory.calls


def test_a_link_that_succeeded_but_timed_out_is_recognised_on_the_next_try(
    client, directory
):
    username = directory.add()

    def link_lands_anyway():
        directory.change(username, google_subjects=frozenset({SUBJECT}))
        raise UserDirectoryUnavailable("ReadTimeoutError", True)

    directory.meanwhile["link_google"] = link_lands_anyway
    assert sign_in(client).status_code == 503
    directory.calls.clear()
    assert sign_in(client).json() == {"username": username}
    assert never_touched(directory)


def test_two_sign_ins_at_once_for_a_new_person_end_in_one_user(service, directory):
    async def both():
        return await asyncio.gather(
            service.username_for(google_token()), service.username_for(google_token())
        )

    first, second = asyncio.run(both())
    (user,) = directory.users.values()
    assert first == second == user.username
    assert user.status == "CONFIRMED" and user.google_subjects == {SUBJECT}


def test_a_link_another_request_made_first_is_not_an_error(client, directory):
    username = directory.add()
    directory.meanwhile["link_google"] = lambda: directory.change(
        username, google_subjects=frozenset({SUBJECT})
    )
    assert sign_in(client).json() == {"username": username}


def test_a_second_request_finding_the_first_ones_unfinished_user_finishes_it(
    client, directory
):
    # The first request has created the user and nothing more.
    unfinished = directory.add(status="FORCE_CHANGE_PASSWORD")
    assert sign_in(client).json() == {"username": unfinished}
    (user,) = directory.users.values()
    assert user.status == "CONFIRMED" and user.google_subjects == {SUBJECT}


def test_many_sign_ins_at_once_still_end_in_one_user(service, directory):
    async def all_of_them():
        return await asyncio.gather(
            *(service.username_for(google_token()) for _ in range(8))
        )

    usernames = set(asyncio.run(all_of_them()))
    assert len(usernames) == 1 and len(directory.users) == 1


def test_a_web_sign_in_racing_the_link_wins_and_nothing_is_deleted(client, directory):
    directory.meanwhile["link_google"] = lambda: directory.google_users.add(SUBJECT)
    assert sign_in(client).json() == {"username": f"google_{SUBJECT}"}
    # The user made for this sign-in stays: an ordinary account its owner
    # can reach with "Forgot password".
    (left,) = directory.users.values()
    assert left.status == "CONFIRMED" and not left.google_subjects


def test_an_email_confirmed_during_the_sign_in_is_not_acted_on_until_read_again(
    client, directory
):
    username = directory.add(status="UNCONFIRMED", verified=False)
    directory.meanwhile["user_with_email"] = lambda: None
    assert sign_in(client).status_code == 409
    # The code is entered: the account is theirs and the next try links it.
    directory.change(username, status="CONFIRMED", email_verified=True)
    assert sign_in(client).json() == {"username": username}
    assert len(directory.users) == 1


def test_an_address_taken_between_the_lookup_and_the_create_is_used(client, directory):
    directory.meanwhile["create_user"] = lambda: directory.add()
    response = sign_in(client)
    assert response.status_code == 200
    (user,) = directory.users.values()
    assert response.json() == {"username": user.username}


def test_an_address_taken_by_an_unconfirmed_sign_up_meanwhile_is_left_alone(
    client, directory
):
    directory.meanwhile["create_user"] = lambda: directory.add(
        status="UNCONFIRMED", verified=False
    )
    assert sign_in(client).status_code == 409
    (user,) = directory.users.values()
    assert user.status == "UNCONFIRMED"


def test_a_refused_link_nobody_can_explain_is_a_409_and_deletes_nothing(
    client, directory
):
    username = directory.add()
    directory.link_google = lambda *_: asyncio.sleep(0, result=False)
    assert sign_in(client).status_code == 409
    assert username in directory.users


# ------------------------------------------------------------- the endpoint


@pytest.mark.parametrize(
    "claims",
    [{"azp": "another-app"}, {"email_verified": False}, {"aud": "another-site"}],
)
def test_an_invalid_token_touches_nothing(client, directory, claims):
    response = sign_in(client, **claims)
    assert response.status_code == 401
    assert directory.calls == []


@pytest.mark.parametrize("body", [{}, {"id_token": ""}, {"id_token": "x" * 5000}])
def test_a_malformed_request_is_refused(client, directory, body):
    assert client.post(URL, json=body).status_code == 422
    assert directory.calls == []


def test_a_malformed_request_is_not_echoed_into_the_logs(client, caplog):
    with caplog.at_level(logging.DEBUG):
        client.post(URL, json={"id_token": "s3cret-token" * 500})
    assert "s3cret-token" not in caplog.text


def test_it_is_absent_until_configured():
    app.dependency_overrides[get_google_sign_in_service] = lambda: None
    limiter.reset()
    try:
        response = TestClient(app).post(URL, json={"id_token": google_token()})
    finally:
        app.dependency_overrides.pop(get_google_sign_in_service, None)
    assert response.status_code == 404


def test_the_default_configuration_has_it_switched_off():
    get_google_sign_in_service.cache_clear()
    assert get_google_sign_in_service() is None


def test_repeated_calls_from_one_address_are_limited(client):
    statuses = [sign_in(client).status_code for _ in range(11)]
    assert statuses[:10] == [200] * 10 and statuses[10] == 429


def test_no_email_or_google_id_is_logged(client, directory, caplog):
    directory.add()
    with caplog.at_level(logging.DEBUG):
        sign_in(client)
        sign_in(client, azp="another-app")
    assert EMAIL not in caplog.text and SUBJECT not in caplog.text


# ------------------------------------------------------ the real directory
# Over moto's Cognito: a stand-in for the service, not the service itself.


@pytest.fixture
def pool():
    with mock_aws():
        cognito = boto3.client("cognito-idp", region_name="ap-south-1")
        pool_id = cognito.create_user_pool(
            PoolName="test",
            UsernameAttributes=["email"],
            AutoVerifiedAttributes=["email"],
        )["UserPool"]["Id"]
        yield cognito, CognitoUserDirectory(cognito, pool_id), pool_id


def test_a_created_user_is_unfinished_until_given_a_password(pool):
    cognito, directory, pool_id = pool
    created = asyncio.run(directory.create_user(EMAIL))
    assert created == DirectoryUser(
        created.username, "FORCE_CHANGE_PASSWORD", True, True, frozenset()
    )
    # Found by the address, read straight from the user (not a search).
    assert asyncio.run(directory.user_with_email(EMAIL)) == created

    asyncio.run(directory.set_unknown_password(created.username))
    asyncio.run(directory.set_unknown_password(created.username))
    finished = asyncio.run(directory.user_with_email(EMAIL))
    assert finished == dataclasses.replace(created, status="CONFIRMED")


def test_a_taken_address_is_reported_not_raised(pool):
    _, directory, _ = pool
    asyncio.run(directory.create_user(EMAIL))
    assert asyncio.run(directory.create_user(EMAIL)) is None


def test_nobody_is_found_for_an_unknown_address_or_google_account(pool):
    _, directory, _ = pool
    assert asyncio.run(directory.user_with_email(EMAIL)) is None
    assert asyncio.run(directory.google_user(SUBJECT)) is None


def test_users_are_read_one_at_a_time_never_searched_for(pool):
    cognito, directory, pool_id = pool
    asked = []
    cognito.list_users = lambda **_: pytest.fail("ListUsers is eventually consistent")
    cognito.admin_get_user = lambda **kwargs: (
        asked.append(kwargs)
        or {
            "Username": "abc",
            "UserStatus": "CONFIRMED",
            "Enabled": True,
            "UserAttributes": [
                {"Name": "email_verified", "Value": "true"},
                {
                    "Name": "identities",
                    "Value": '[{"providerName":"Google","userId":"42"},'
                    '{"providerName":"Other","userId":"7"}]',
                },
            ],
        }
    )
    by_email = asyncio.run(directory.user_with_email(EMAIL))
    by_google_id = asyncio.run(directory.google_user(SUBJECT))
    assert by_email == by_google_id
    assert by_email == DirectoryUser("abc", "CONFIRMED", True, True, frozenset({"42"}))
    assert [call["Username"] for call in asked] == [EMAIL, f"Google_{SUBJECT}"]


def test_the_link_call_names_google_by_its_account_id(pool):
    cognito, directory, pool_id = pool
    sent = {}
    cognito.admin_link_provider_for_user = lambda **kwargs: sent.update(kwargs) or {}
    assert asyncio.run(directory.link_google("abc", SUBJECT)) is True
    assert sent == {
        "UserPoolId": pool_id,
        "DestinationUser": {"ProviderName": "Cognito", "ProviderAttributeValue": "abc"},
        "SourceUser": {
            "ProviderName": "Google",
            "ProviderAttributeName": "Cognito_Subject",
            "ProviderAttributeValue": SUBJECT,
        },
    }


def _failing(code):
    def fail(**_):
        raise ClientError({"Error": {"Code": code}}, "x")

    return fail


def test_a_refused_link_is_reported_not_raised(pool):
    cognito, directory, _ = pool
    cognito.admin_link_provider_for_user = _failing("InvalidParameterException")
    assert asyncio.run(directory.link_google("abc", SUBJECT)) is False


@pytest.mark.parametrize(
    ("code", "retryable"),
    [("TooManyRequestsException", True), ("AccessDeniedException", False)],
)
def test_any_other_cognito_error_is_one_typed_failure(pool, code, retryable):
    cognito, directory, _ = pool
    cognito.admin_get_user = _failing(code)
    with pytest.raises(UserDirectoryUnavailable) as raised:
        asyncio.run(directory.user_with_email(EMAIL))
    assert (raised.value.code, raised.value.retryable) == (code, retryable)


def test_sign_in_never_deletes_a_user():
    assert not hasattr(CognitoUserDirectory, "delete_user")
