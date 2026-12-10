"""Server-side Cognito user administration, done with IAM.

Two jobs, and nothing else:

* Account deletion. The browser cannot delete a Google user itself (DeleteUser
  needs the aws.cognito.signin.user.admin scope, which our app clients do not
  grant).
* Native Google sign-in on Android (AMBRACE-119): finding the Cognito user a
  Google account belongs to, or creating one and linking Google to it.

The Lambda role may call exactly the actions used here, on this environment's
user pool only (infra/app/main.tf).
"""

import asyncio
import json
import secrets
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import settings

# Worth retrying: Cognito is busy or failing. Anything else (AccessDenied,
# ResourceNotFound, InvalidParameter) is a configuration fault that a retry
# cannot fix.
_RETRYABLE_CODES = frozenset(
    {"TooManyRequestsException", "InternalErrorException", "ThrottlingException"}
)


class UserDirectoryUnavailable(Exception):
    """Cognito refused or could not be reached.

    `code` is the AWS error code (never personal data) and `retryable` says
    whether the same call may succeed later.
    """

    def __init__(self, code: str, retryable: bool):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


# The name of the Google provider on the user pool (infra/app/cognito.tf). A
# person who signed in with Google on the web is the user "Google_<google id>".
GOOGLE_PROVIDER = "Google"


@dataclass(frozen=True)
class DirectoryUser:
    """An email/password user, as far as sign-in decisions need to know it."""

    username: str
    status: str
    enabled: bool
    email_verified: bool
    # Google accounts already linked to this user.
    google_subjects: frozenset[str]


def _directory_user(user: dict[str, Any]) -> DirectoryUser:
    attributes = {a["Name"]: a.get("Value", "") for a in user.get("Attributes", [])}
    try:
        identities = json.loads(attributes.get("identities") or "[]")
    except ValueError:
        identities = []
    return DirectoryUser(
        username=user["Username"],
        status=user.get("UserStatus", ""),
        enabled=bool(user.get("Enabled", False)),
        email_verified=attributes.get("email_verified") == "true",
        google_subjects=frozenset(
            str(identity.get("userId"))
            for identity in identities
            if isinstance(identity, dict)
            and identity.get("providerName") == GOOGLE_PROVIDER
        ),
    )


class CognitoUserDirectory:
    def __init__(self, client: Any, user_pool_id: str):
        self.client = client
        self.user_pool_id = user_pool_id

    async def _request(
        self, operation: str, expected: frozenset[str] = frozenset(), **arguments: Any
    ) -> dict[str, Any] | str:
        """Run one Cognito call. An error code listed in `expected` is returned
        as a string for the caller to act on; any other failure raises."""
        try:
            return await asyncio.to_thread(
                getattr(self.client, operation),
                UserPoolId=self.user_pool_id,
                **arguments,
            )
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "Unknown")
            if code in expected:
                return code
            raise UserDirectoryUnavailable(code, code in _RETRYABLE_CODES) from None
        except BotoCoreError as error:
            raise UserDirectoryUnavailable(type(error).__name__, True) from None

    # ------------------------------------------------- native Google sign-in

    async def google_username(self, subject: str) -> str | None:
        """The user name of this Google account's own user (made by a web
        sign-in), exactly as Cognito stores it, or None."""
        found = await self._request(
            "admin_get_user",
            frozenset({"UserNotFoundException"}),
            Username=f"{GOOGLE_PROVIDER}_{subject}",
        )
        return None if isinstance(found, str) else found["Username"]

    async def password_user_with_email(self, email: str) -> DirectoryUser | None:
        """The email/password user with this address, if there is one.

        `email` must already be validated: it goes into a search filter.
        """
        found = await self._request("list_users", Filter=f'email = "{email}"', Limit=20)
        assert not isinstance(found, str)
        for user in found.get("Users", []):
            # Google users carry the same address but are not password users.
            if user.get("UserStatus") == "EXTERNAL_PROVIDER":
                continue
            candidate = _directory_user(user)
            # Anyone can write an address they have not proved into their own
            # profile. Such a user does not hold it, and must not stand in the
            # way of the person who does. (A sign-up waiting for its code does
            # hold it, so that one is returned.)
            if candidate.email_verified or candidate.status == "UNCONFIRMED":
                return candidate
        return None

    async def create_user(self, email: str) -> str | None:
        """Create a confirmed user with a verified email and no usable
        password; returns the user name, or None if the address was taken in
        the meantime. Cognito sends no email."""
        created = await self._request(
            "admin_create_user",
            frozenset({"UsernameExistsException"}),
            Username=email,
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ],
            MessageAction="SUPPRESS",
        )
        if isinstance(created, str):
            return None
        username = created["User"]["Username"]
        try:
            # A long random password nobody knows; the owner can choose their
            # own later with "Forgot password". The fixed tail satisfies any
            # pool's password rules.
            await self._request(
                "admin_set_user_password",
                Username=username,
                Password=secrets.token_urlsafe(48) + "aA1!",
                Permanent=True,
            )
        except UserDirectoryUnavailable:
            # Never leave a half-made user holding the address.
            await self.delete_user(username)
            raise
        return username

    async def link_google(self, username: str, subject: str) -> bool:
        """Make this Google account sign in as `username`, on the web too.

        False when Cognito refuses, which it does once the Google account has
        a user of its own.
        """
        linked = await self._request(
            "admin_link_provider_for_user",
            frozenset({"InvalidParameterException"}),
            DestinationUser={
                "ProviderName": "Cognito",
                "ProviderAttributeValue": username,
            },
            SourceUser={
                "ProviderName": GOOGLE_PROVIDER,
                "ProviderAttributeName": "Cognito_Subject",
                "ProviderAttributeValue": subject,
            },
        )
        return not isinstance(linked, str)

    async def delete_user(self, username: str) -> None:
        await self._call("admin_delete_user", username)

    # ------------------------------------------------------ account deletion

    async def _call(self, operation: str, username: str) -> None:
        try:
            await asyncio.to_thread(
                getattr(self.client, operation),
                UserPoolId=self.user_pool_id,
                Username=username,
            )
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "Unknown")
            # Already deleted: what a retry after a partial failure finds.
            if code == "UserNotFoundException":
                return
            raise UserDirectoryUnavailable(code, code in _RETRYABLE_CODES) from None
        except BotoCoreError as error:
            # Timeouts and connection failures.
            raise UserDirectoryUnavailable(type(error).__name__, True) from None

    async def sign_out_and_delete(self, username: str) -> None:
        """Revoke every refresh token, then delete the user. Safe to repeat."""
        await self._call("admin_user_global_sign_out", username)
        await self._call("admin_delete_user", username)


@lru_cache(maxsize=1)
def get_user_directory() -> CognitoUserDirectory:
    client = boto3.client(
        "cognito-idp",
        region_name=settings.AWS_REGION,
        config=Config(
            connect_timeout=2,
            # Two calls, up to three attempts each, inside a 30 s request.
            read_timeout=3,
            retries={"mode": "standard", "total_max_attempts": 3},
        ),
    )
    # Unset only when auth is unconfigured, and then no token reaches this.
    return CognitoUserDirectory(client, settings.COGNITO_USER_POOL_ID or "")
