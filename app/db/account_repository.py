"""What account deletion needs from the sessions table.

    USER#<uid>                / *        everything a user owns (swept last)
    DELETED#<sha256 of uid>   / DELETED  the account was deleted

The DELETED item is what refuses an old access token: Cognito access tokens
are checked offline and stay valid until they expire, even after the user is
deleted. It holds only a hash of the id and a time, nothing about the person,
and it is kept: a Cognito `sub` is never reused, so it never needs to expire.
"""

import asyncio
import hashlib
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from app.db.models import utc_now
from app.db.session_repository import RepositoryUnavailable

# BatchWriteItem accepts at most 25 requests.
_BATCH_WRITE_LIMIT = 25
# The table has little write capacity: give throttled deletes time to drain.
_BATCH_WRITE_ATTEMPTS = 5
_BACKOFF_SECONDS = 0.2

Key = dict[str, Any]


def _deleted_key(user_id: str) -> Key:
    digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    return {"pk": {"S": f"DELETED#{digest}"}, "sk": {"S": "DELETED"}}


class AccountRepository:
    def __init__(self, client: Any, table_name: str):
        self.client = client
        self.table_name = table_name

    async def _call(self, operation: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(getattr(self.client, operation), **kwargs)
        except (ClientError, BotoCoreError):
            raise RepositoryUnavailable("Account storage is unavailable") from None

    async def mark_deleted(self, user_id: str) -> None:
        """Written before anything is deleted, so the account is closed at once."""
        await self._call(
            "put_item",
            TableName=self.table_name,
            Item={
                **_deleted_key(user_id),
                "deleted_at": {"S": utc_now().isoformat()},
            },
        )

    async def is_deleted(self, user_id: str) -> bool:
        # Eventually consistent is enough: deletion takes far longer than the
        # replication lag, and the request that deletes holds no other token.
        response = await self._call(
            "get_item",
            TableName=self.table_name,
            Key=_deleted_key(user_id),
            ProjectionExpression="pk",
        )
        return "Item" in response

    async def list_user_keys(self, user_id: str) -> list[Key]:
        """The key of every item in the user's partition."""
        keys: list[Key] = []
        start: Key | None = None
        while True:
            response = await self._call(
                "query",
                TableName=self.table_name,
                KeyConditionExpression="pk = :pk",
                ExpressionAttributeValues={":pk": {"S": f"USER#{user_id}"}},
                ProjectionExpression="pk, sk",
                ConsistentRead=True,
                **({"ExclusiveStartKey": start} if start else {}),
            )
            keys.extend({"pk": i["pk"], "sk": i["sk"]} for i in response["Items"])
            start = response.get("LastEvaluatedKey")
            if not start:
                return keys

    async def delete_items(self, keys: list[Key]) -> None:
        """Delete in batches. Deleting an absent item succeeds, so a retry is safe."""
        for start in range(0, len(keys), _BATCH_WRITE_LIMIT):
            requests: list[dict[str, Any]] = [
                {"DeleteRequest": {"Key": key}}
                for key in keys[start : start + _BATCH_WRITE_LIMIT]
            ]
            for attempt in range(_BATCH_WRITE_ATTEMPTS):
                response = await self._call(
                    "batch_write_item", RequestItems={self.table_name: requests}
                )
                requests = response.get("UnprocessedItems", {}).get(self.table_name, [])
                if not requests:
                    break
                await asyncio.sleep(_BACKOFF_SECONDS * 2**attempt)
            if requests:
                raise RepositoryUnavailable("Account storage is unavailable")
