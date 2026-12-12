"""Server-side Cognito user administration, done with IAM.

Two jobs, and nothing else:

* Account deletion. The browser cannot delete a Google user itself (DeleteUser
  needs the aws.cognito.signin.user.admin scope, which our app clients do not
  grant).
* Native Google sign-in on Android (AMBRACE-119): finding the Cognito user a
  Google account belongs to, or creating one and linking Google to it.

The Lambda role may call exactly the actions used here, on this environment's
user pool only (infra/app/main.tf, infra/app/google_sign_in.tf).
"""

import asyncio
import secrets
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import settings
from app.google_sign_in.identities import GOOGLE_PROVIDER, linked_google_subjects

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


@dataclass(frozen=True)
class DirectoryUser:
    """A user, as far as sign-in decisions need to know it."""

    username: str
    status: str
    enabled: bool
    email_verified: bool
    # Google accounts already linked to this user.
    google_subjects: frozenset[str]


def _directory_user(user: dict[str, Any]) -> DirectoryUser:
    # AdminGetUser calls the list UserAttributes, AdminCreateUser Attributes.
    listed = user.get("UserAttributes") or user.get("Attributes") or []
    attributes = {a["Name"]: a.get("Value", "") for a in listed}
    return DirectoryUser(
        username=user["Username"],
        status=user.get("UserStatus", ""),
        enabled=bool(user.get("Enabled", False)),
        email_verified=attributes.get("email_verified") == "true",
        google_subjects=linked_google_subjects(attributes.get("identities")),
    )


class CognitoUserDirectory:
    def __init__(self, client: Any, user_pool_id: str):
        self.client = client
        self.user_pool_id = user_pool_id

    async def _request(
        self, operation: str, *, none_on: str = "", **arguments: Any
    ) -> dict[str, Any] | None:
        """Run one Cognito call on this pool.

        The error code `none_on` is an answer the caller expects, returned as
        None. Any other failure raises UserDirectoryUnavailable.
        """
        try:
            return await asyncio.to_thread(
                getattr(self.client, operation),
                UserPoolId=self.user_pool_id,
                **arguments,
            )
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "Unknown")
            if code == none_on:
                return None
            raise UserDirectoryUnavailable(code, code in _RETRYABLE_CODES) from None
        except BotoCoreError as error:
            # Timeouts and connection failures.
            raise UserDirectoryUnavailable(type(error).__name__, True) from None

    # ------------------------------------------------- native Google sign-in
    # Users are read one at a time with AdminGetUser, never searched for:
    # ListUsers is eventually consistent, so it can show a user as it was.

    async def _user(self, username: str) -> DirectoryUser | None:
        found = await self._request(
            "admin_get_user", none_on="UserNotFoundException", Username=username
        )
        return _directory_user(found) if found else None

    async def google_user(self, subject: str) -> DirectoryUser | None:
        """The user this Google account signs in as, found by Google's own
        account id: the user a web sign-in made for it ("Google_<id>")."""
        return await self._user(f"{GOOGLE_PROVIDER}_{subject}")

    async def user_with_email(self, email: str) -> DirectoryUser | None:
        """The email/password user who signs in with this address. The address
        is the sign-in name in our pools, so at most one user has it."""
        return await self._user(email)

    async def create_user(self, email: str) -> DirectoryUser | None:
        """Create a user with a verified email. Cognito sends no email.

        None if the address was taken in the meantime. The new user is not
        usable yet: see set_unknown_password.
        """
        created = await self._request(
            "admin_create_user",
            none_on="UsernameExistsException",
            Username=email,
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ],
            MessageAction="SUPPRESS",
        )
        return _directory_user(created["User"]) if created else None

    async def set_unknown_password(self, username: str) -> None:
        """Finish a user made by create_user: a long random password nobody
        knows, which makes the user CONFIRMED. The owner can choose their own
        later with "Forgot password". Safe to repeat."""
        await self._request(
            "admin_set_user_password",
            Username=username,
            # The fixed tail satisfies any pool's password rules.
            Password=secrets.token_urlsafe(48) + "aA1!",
            Permanent=True,
        )

    async def link_google(self, username: str, subject: str) -> bool:
        """Make this Google account sign in as `username`, on the web too.

        False when Cognito refuses. It does not say why (the Google account
        has a user of its own, or is linked already), so the caller reads the
        users again to find out.
        """
        linked = await self._request(
            "admin_link_provider_for_user",
            none_on="InvalidParameterException",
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
        return linked is not None

    # ------------------------------------------------------ account deletion

    async def sign_out_and_delete(self, username: str) -> None:
        """Revoke every refresh token, then delete the user. Safe to repeat:
        a user already deleted is what a retry after a partial failure finds."""
        for operation in ("admin_user_global_sign_out", "admin_delete_user"):
            await self._request(
                operation, none_on="UserNotFoundException", Username=username
            )


@lru_cache(maxsize=1)
def get_user_directory() -> CognitoUserDirectory:
    client = boto3.client(
        "cognito-idp",
        region_name=settings.AWS_REGION,
        config=Config(
            connect_timeout=2,
            # Up to three attempts a call. Account deletion makes two calls and
            # a Google sign-in at most eight, inside a 30 s request.
            read_timeout=3,
            retries={"mode": "standard", "total_max_attempts": 3},
        ),
    )
    # Unset only when auth is unconfigured, and then no token reaches this.
    return CognitoUserDirectory(client, settings.COGNITO_USER_POOL_ID or "")
