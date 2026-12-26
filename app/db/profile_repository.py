"""One profile item per user, in the same table and partition as their sessions.

Key: pk = USER#<user id>, sk = PROFILE. Session history only lists SESSION#
items, so the profile never appears there.
"""

import asyncio
import datetime
from collections.abc import Callable
from typing import Any, Literal, TypeIs

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, Field

from app.db.account_fence import (
    account_open_check,
    cancellation_reasons,
    raise_if_account_closed,
)
from app.db.models import utc_now
from app.db.session_repository import RepositoryUnavailable
from app.domain.viva_language import DEFAULT_VIVA_LANGUAGE, VivaLanguage

Board = Literal["CBSE", "ICSE", "STATE_BOARD", "OTHER"]
# Who the person is, as onboarding asks it. Only student and teacher can be
# chosen (PUT /me refuses parent); parent stays so profiles saved as one still
# load, with a teacher's powers, until a parent role gets its own permissions.
# A future school admin is a role inside an organisation, not an account type.
AccountType = Literal["student", "teacher", "parent"]
EducatorType = Literal["teacher", "parent"]


def is_educator(account_type: AccountType) -> TypeIs[EducatorType]:
    """The one place that decides who may own groups. Never check "teacher" alone."""
    return account_type != "student"


MIN_CLASS_LEVEL = 5
MAX_CLASS_LEVEL = 12


class UserProfile(BaseModel):
    """What a person tells us once, after signing in."""

    name: str
    # E.164, e.g. +919876543210. None only on profiles saved before it was
    # required. Shown to its owner only; never copied into groups.
    phone_number: str | None = None
    # Profiles saved before account types existed are students.
    account_type: AccountType = "student"
    class_level: int | None = None
    # Optional: onboarding only insists on a name and a class.
    board: Board | None = None
    school_name: str | None = None
    school_address: str | None = None
    # The language Ambrace leads conversations in. Profiles saved before it
    # existed speak English.
    preferred_language: VivaLanguage = DEFAULT_VIVA_LANGUAGE
    # The subjects a student studies, as catalog IDs for their class. Empty
    # means not chosen: the apps then offer every subject.
    subject_ids: list[str] = Field(default_factory=list)
    # Which consent wording this account type agreed to, and when (server time).
    # None until then. Set by the repository, like the times below: consent is
    # stored beside the profile, so that saving a profile cannot change it.
    consent_version: str | None = None
    consent_at: datetime.datetime | None = None
    # Values supplied by a caller are ignored on save.
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None


# Kept outside the profile's own data (see UserProfile.consent_at).
_NOT_IN_DATA = {"consent_version", "consent_at", "created_at", "updated_at"}


def _consent_prefix(account_type: AccountType) -> str:
    """Consent is one attribute per account type and wording, holding its time.

    Students and teachers agree to different sentences. An attribute is only
    ever added (if_not_exists), so the first time stands whatever overlaps.
    """
    return f"consent#{account_type}#"


# A person's own saves rarely overlap, and never this many times in a row.
_CHANGE_ATTEMPTS = 4


class _Overtaken(RepositoryUnavailable):
    """Another write to the profile got there first; nothing was written."""


class ProfileRepository:
    """Read and replace the caller's own profile.

    The user id always comes from the verified token, never from a request
    body, so one user cannot read or overwrite another user's profile.
    """

    def __init__(self, client: Any, table_name: str):
        self.client = client
        self.table_name = table_name

    @staticmethod
    def _key(user_id: str) -> dict[str, Any]:
        return {"pk": {"S": f"USER#{user_id}"}, "sk": {"S": "PROFILE"}}

    @staticmethod
    def _decode(item: dict[str, Any]) -> UserProfile:
        profile = UserProfile.model_validate_json(item["data"]["S"])
        profile.created_at = datetime.datetime.fromisoformat(item["created_at"]["S"])
        profile.updated_at = datetime.datetime.fromisoformat(item["updated_at"]["S"])
        prefix = _consent_prefix(profile.account_type)
        agreed = [name for name in item if name.startswith(prefix)]
        profile.consent_version = profile.consent_at = None
        if agreed:
            # Versions are months (2026-12), so the last one is the newest.
            latest = max(agreed)
            profile.consent_version = latest.removeprefix(prefix)
            profile.consent_at = datetime.datetime.fromisoformat(item[latest]["S"])
        return profile

    async def _call(self, operation: str, **kwargs: Any) -> dict[str, Any]:
        """Keep the synchronous SDK off the event loop and hide provider details."""
        try:
            return await asyncio.to_thread(
                getattr(self.client, operation), TableName=self.table_name, **kwargs
            )
        except (ClientError, BotoCoreError):
            raise RepositoryUnavailable("Profile storage is unavailable") from None

    async def get(self, user_id: str) -> UserProfile | None:
        response = await self._call(
            "get_item", Key=self._key(user_id), ConsistentRead=True
        )
        if "Item" not in response:
            return None
        return self._decode(response["Item"])

    async def save(
        self,
        user_id: str,
        profile: UserProfile,
        consent_version: str | None = None,
    ) -> UserProfile:
        """Create or replace the whole profile in one atomic write.

        With a consent version (onboarding), the consent is recorded in the
        same write. Without one, any recorded consent is left alone.

        The first save records when the profile was created; later saves keep
        that time and only move updated_at. The latest save wins, every detail
        of it, so a detail that can change on its own goes through `change`.

        The write is refused once the account is deleted, so a save that was
        already running cannot bring the profile back.
        """
        expression = (
            "SET #data = :data, updated_at = :now, "
            "created_at = if_not_exists(created_at, :now)"
        )
        names = {"#data": "data"}
        if consent_version is not None:
            expression += ", #consent = if_not_exists(#consent, :now)"
            names["#consent"] = _consent_prefix(profile.account_type) + consent_version
        return await self._update(
            user_id,
            {
                "UpdateExpression": expression,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {
                    ":data": {"S": profile.model_dump_json(exclude=_NOT_IN_DATA)},
                    ":now": {"S": utc_now().isoformat()},
                },
            },
        )

    async def change(
        self, user_id: str, apply: Callable[[UserProfile], UserProfile]
    ) -> UserProfile | None:
        """Save `apply(stored profile)`; None if there is no profile.

        Written only if the profile is still the one `apply` was given, and
        otherwise done again from the newer one. So `apply` can run more than
        once, and whatever it checks still holds when the write commits.
        """
        for _ in range(_CHANGE_ATTEMPTS):
            response = await self._call(
                "get_item", Key=self._key(user_id), ConsistentRead=True
            )
            if "Item" not in response:
                return None
            item = response["Item"]
            changed = apply(self._decode(item))
            try:
                return await self._update(
                    user_id,
                    {
                        "UpdateExpression": "SET #data = :data, updated_at = :now",
                        "ConditionExpression": "#data = :read",
                        "ExpressionAttributeNames": {"#data": "data"},
                        "ExpressionAttributeValues": {
                            ":data": {
                                "S": changed.model_dump_json(exclude=_NOT_IN_DATA)
                            },
                            ":read": item["data"],
                            ":now": {"S": utc_now().isoformat()},
                        },
                    },
                )
            except _Overtaken:
                continue
        raise RepositoryUnavailable("Profile storage is unavailable")

    async def record_consent(
        self, user_id: str, account_type: AccountType, consent_version: str
    ) -> UserProfile:
        """Record the consent and nothing else. The first time it was given stands."""
        return await self._update(
            user_id,
            {
                "UpdateExpression": "SET #consent = if_not_exists(#consent, :now)",
                # Never create an item that has consent but no profile.
                "ConditionExpression": "attribute_exists(pk)",
                "ExpressionAttributeNames": {
                    "#consent": _consent_prefix(account_type) + consent_version
                },
                "ExpressionAttributeValues": {":now": {"S": utc_now().isoformat()}},
            },
        )

    async def _update(self, user_id: str, update: dict[str, Any]) -> UserProfile:
        """Update the profile item, unless the account is deleted, and read it back."""
        items = [
            {
                "Update": {
                    "TableName": self.table_name,
                    "Key": self._key(user_id),
                    **update,
                }
            },
            account_open_check(self.table_name, user_id),
        ]
        try:
            await asyncio.to_thread(
                self.client.transact_write_items, TransactItems=items
            )
        except ClientError as error:
            raise_if_account_closed(error, 1)
            overtaken = {"ConditionalCheckFailed", "TransactionConflict"}
            if overtaken.intersection(cancellation_reasons(error)):
                raise _Overtaken("Profile storage is unavailable") from None
            raise RepositoryUnavailable("Profile storage is unavailable") from None
        except BotoCoreError:
            raise RepositoryUnavailable("Profile storage is unavailable") from None
        # A transaction returns no item: read back what was saved.
        saved = await self.get(user_id)
        if saved is None:
            raise RepositoryUnavailable("Profile storage is unavailable")
        return saved
