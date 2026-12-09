"""Server-side Cognito user administration: only what account deletion needs.

The browser cannot delete a Google user itself (DeleteUser needs the
aws.cognito.signin.user.admin scope, which our app client does not grant), so
the backend does it with IAM. The Lambda role may call exactly these two
actions, on this environment's user pool only (infra/app/main.tf).
"""

import asyncio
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


class CognitoUserDirectory:
    def __init__(self, client: Any, user_pool_id: str):
        self.client = client
        self.user_pool_id = user_pool_id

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
