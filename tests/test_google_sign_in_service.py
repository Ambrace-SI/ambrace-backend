"""POST /api/v1/auth/google: which Cognito user a Google account signs in as.

The real service and endpoint run over an in-memory user directory that keeps
Cognito's rules that matter here: one password user per email, and a Google
account that has its own user cannot be linked to another.
"""

import asyncio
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


class FakeDirectory:
    def __init__(self):
        self.users: dict[str, DirectoryUser] = {}
        self.emails: dict[str, str] = {}
        self.google_users: set[str] = set()
        self.calls: list[str] = []
        self.fail_on: str | None = None
        self._next = 0

    def _called(self, name: str) -> None:
        self.calls.append(name)
        if self.fail_on == name:
            raise UserDirectoryUnavailable("InternalErrorException", True)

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

    async def google_username(self, subject):
        self._called("google_username")
        return f"google_{subject}" if subject in self.google_users else None

    async def password_user_with_email(self, email):
        self._called("password_user_with_email")
        username = self.emails.get(email)
        return self.users[username] if username else None

    async def create_user(self, email):
        self._called("create_user")
        if email in self.emails:
            return None
        return self.add(email)

    async def link_google(self, username, subject):
        self._called("link_google")
        if subject in self.google_users:
            return False
        user = self.users[username]
        self.users[username] = DirectoryUser(
            username,
            user.status,
            user.enabled,
            user.email_verified,
            user.google_subjects | {subject},
        )
        return True

    async def delete_user(self, username):
        self._called("delete_user")
        del self.users[username]
        self.emails = {e: u for e, u in self.emails.items() if u != username}


@pytest.fixture
def directory():
    return FakeDirectory()


@pytest.fixture
def client(directory, monkeypatch):
    service = GoogleSignInService(make_verifier(monkeypatch), directory)
    app.dependency_overrides[get_google_sign_in_service] = lambda: service
    limiter.reset()
    yield TestClient(app)
    app.dependency_overrides.pop(get_google_sign_in_service, None)


def sign_in(client, **claims):
    return client.post(URL, json={"id_token": google_token(**claims)})


def test_a_new_person_gets_a_user_with_google_linked(client, directory):
    response = sign_in(client)
    assert response.status_code == 200
    username = response.json()["username"]
    assert response.json() == {"username": username}
    assert directory.users[username].google_subjects == {SUBJECT}
    assert response.headers["cache-control"] == "no-store"


def test_signing_in_again_reuses_the_same_user(client, directory):
    first = sign_in(client).json()["username"]
    assert sign_in(client).json()["username"] == first
    assert len(directory.users) == 1
    assert directory.calls.count("create_user") == 1
    assert directory.calls.count("link_google") == 1


def test_a_web_google_user_keeps_their_own_user(client, directory):
    directory.google_users.add(SUBJECT)
    assert sign_in(client).json() == {"username": f"google_{SUBJECT}"}
    assert directory.users == {}


def test_a_password_user_with_the_same_verified_email_is_linked(client, directory):
    existing = directory.add()
    assert sign_in(client).json() == {"username": existing}
    assert directory.users[existing].google_subjects == {SUBJECT}
    # Their own password still works: it is never replaced.
    assert "delete_user" not in directory.calls


@pytest.mark.parametrize(
    "user",
    [
        {"status": "UNCONFIRMED", "verified": False},
        {"status": "FORCE_CHANGE_PASSWORD"},
    ],
    ids=["code-never-entered", "left-half-made"],
)
def test_a_user_that_never_signed_in_is_replaced_not_linked(client, directory, user):
    """Whoever started it may not own the address; their password must die."""
    squatter = directory.add(**user)
    username = sign_in(client).json()["username"]
    assert username != squatter
    assert squatter not in directory.users
    assert directory.users[username].google_subjects == {SUBJECT}


@pytest.mark.parametrize(
    "user",
    [
        {"enabled": False},
        {"verified": False},
        {"google": [OTHER_SUBJECT]},
        {"status": "RESET_REQUIRED"},
    ],
    ids=[
        "switched-off",
        "email-never-checked",
        "another-google-account",
        "reset-pending",
    ],
)
def test_a_user_that_must_not_be_linked_is_sent_to_their_password(
    client, directory, user
):
    existing = directory.add(**user)
    response = sign_in(client)
    assert response.status_code == 409
    assert "email and password" in response.json()["detail"]
    assert SUBJECT not in directory.users[existing].google_subjects
    assert "link_google" not in directory.calls


@pytest.mark.parametrize(
    "claims", [{"email": "asha@school.example"}], ids=["not-googles-mailbox"]
)
def test_an_address_google_does_not_run_is_never_matched_by_email(
    client, directory, claims
):
    """Google's `email_verified` is old news there: the address may have a new owner."""
    existing = directory.add("asha@school.example")
    assert sign_in(client, **claims).status_code == 409
    assert directory.users[existing].google_subjects == frozenset()
    assert "create_user" not in directory.calls and "link_google" not in directory.calls


def test_nor_is_a_user_created_for_it(client, directory):
    assert sign_in(client, email="asha@school.example").status_code == 409
    assert directory.users == {}


def test_but_a_link_made_earlier_still_signs_in(client, directory):
    existing = directory.add("asha@school.example", google=[SUBJECT])
    response = sign_in(client, email="asha@school.example")
    assert response.json() == {"username": existing}


def test_a_workspace_address_is_googles_own(client, directory):
    existing = directory.add("asha@school.example")
    response = sign_in(client, email="asha@school.example", hd="school.example")
    assert response.json() == {"username": existing}


def test_an_address_taken_mid_request_is_found_on_the_second_pass(client, directory):
    create = directory.create_user

    async def lose_the_race(email):
        directory.add(email)
        directory.create_user = create
        return None

    directory.create_user = lose_the_race
    username = sign_in(client).json()["username"]
    assert directory.users[username].google_subjects == {SUBJECT}
    assert len(directory.users) == 1


def test_a_web_sign_in_racing_the_link_wins(client, directory):
    link = directory.link_google

    async def google_user_appears(username, subject):
        directory.google_users.add(subject)
        return await link(username, subject)

    directory.link_google = google_user_appears
    assert sign_in(client).json() == {"username": f"google_{SUBJECT}"}


def test_a_refused_link_with_no_explanation_is_a_503(client, directory):
    async def refuse(username, subject):
        return False

    directory.link_google = refuse
    assert sign_in(client).status_code == 503
    # The user made for this sign-in is not left holding the address.
    assert directory.users == {}


def test_a_refused_link_never_deletes_an_account_that_was_already_there(
    client, directory
):
    existing = directory.add()

    async def refuse(username, subject):
        return False

    directory.link_google = refuse
    assert sign_in(client).status_code == 503
    assert existing in directory.users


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


@pytest.mark.parametrize(
    "step",
    ["google_username", "password_user_with_email", "create_user", "link_google"],
)
def test_a_cognito_failure_is_a_retryable_503(client, directory, step):
    directory.fail_on = step
    response = sign_in(client)
    assert response.status_code == 503
    # A retry after the failure clears finishes the job with one user.
    directory.fail_on = None
    assert sign_in(client).status_code == 200
    assert len(directory.users) == 1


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


def test_create_then_find_over_cognito(pool):
    cognito, directory, pool_id = pool
    username = asyncio.run(directory.create_user(EMAIL))
    found = asyncio.run(directory.password_user_with_email(EMAIL))
    assert found == DirectoryUser(username, "CONFIRMED", True, True, frozenset())
    # No temporary password is left behind and no invitation was sent.
    user = cognito.admin_get_user(UserPoolId=pool_id, Username=username)
    assert user["UserStatus"] == "CONFIRMED"


def test_a_taken_address_is_reported_not_raised(pool):
    _, directory, _ = pool
    asyncio.run(directory.create_user(EMAIL))
    assert asyncio.run(directory.create_user(EMAIL)) is None


def test_nobody_is_found_for_an_unknown_address_or_google_account(pool):
    _, directory, _ = pool
    assert asyncio.run(directory.password_user_with_email(EMAIL)) is None
    assert asyncio.run(directory.google_username(SUBJECT)) is None


def test_a_google_web_user_is_not_a_password_user(pool):
    cognito, directory, pool_id = pool

    def as_listed(**_):
        return {
            "Users": [
                {
                    "Username": f"google_{SUBJECT}",
                    "UserStatus": "EXTERNAL_PROVIDER",
                    "Enabled": True,
                    "Attributes": [{"Name": "email", "Value": EMAIL}],
                }
            ]
        }

    cognito.list_users = as_listed
    assert asyncio.run(directory.password_user_with_email(EMAIL)) is None


def test_linked_google_accounts_are_read_from_identities(pool):
    cognito, directory, _ = pool

    def as_listed(**_):
        return {
            "Users": [
                {
                    "Username": "abc",
                    "UserStatus": "CONFIRMED",
                    "Enabled": True,
                    "Attributes": [
                        {"Name": "email_verified", "Value": "true"},
                        {
                            "Name": "identities",
                            "Value": '[{"providerName":"Google","userId":"42"},'
                            '{"providerName":"Other","userId":"7"}]',
                        },
                    ],
                }
            ]
        }

    cognito.list_users = as_listed
    found = asyncio.run(directory.password_user_with_email(EMAIL))
    assert found is not None and found.google_subjects == {"42"}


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


def test_a_user_whose_password_cannot_be_set_is_not_left_behind(pool):
    cognito, directory, pool_id = pool

    def fail(**_):
        raise ClientError({"Error": {"Code": "InternalErrorException"}}, "x")

    cognito.admin_set_user_password = fail
    with pytest.raises(UserDirectoryUnavailable):
        asyncio.run(directory.create_user(EMAIL))
    assert cognito.list_users(UserPoolId=pool_id)["Users"] == []


def test_an_unproved_address_on_someone_elses_profile_is_not_the_account():
    """A signed-in user can write any address into their own profile."""
    import asyncio

    from app.core.auth.cognito_admin import CognitoUserDirectory

    def row(username, status, verified):
        return {
            "Username": username,
            "UserStatus": status,
            "Enabled": True,
            "Attributes": [{"Name": "email_verified", "Value": verified}],
        }

    class Client:
        def __init__(self, users):
            self.users = users

        def list_users(self, **_):
            return {"Users": self.users}

    def found(users):
        directory = CognitoUserDirectory(Client(users), "pool")
        user = asyncio.run(directory.password_user_with_email(EMAIL))
        return user.username if user else None

    claimant = row("claimant", "CONFIRMED", "false")
    assert found([claimant]) is None
    assert found([claimant, row("owner", "CONFIRMED", "true")]) == "owner"
    assert found([row("google_1", "EXTERNAL_PROVIDER", "true")]) is None
    assert found([row("signing-up", "UNCONFIRMED", "false")]) == "signing-up"
