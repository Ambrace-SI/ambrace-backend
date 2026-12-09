"""Viva transcripts as their own items in the sessions table.

    USER#<uid> / TRANSCRIPT#<sid>   written once when the viva is concluded

Kept apart from the session item (USER#<uid> / SESSION#<sid>) so that it is
not rewritten with every session change (feedback lease, feedback, rename)
and not read by history queries, which match only SESSION#. Implements
`TranscriptStore`; an S3 adapter can replace it without changing callers.
"""

import asyncio
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from app.db.account_fence import (
    account_open_check,
    cancellation_reasons,
    raise_if_account_closed,
)
from app.db.session_repository import (
    MAX_ITEM_BYTES,
    RepositoryUnavailable,
    SessionTooLarge,
    item_size_bytes,
    validate_session_id,
)
from app.evaluation.contracts import Transcript


class TranscriptRepository:
    def __init__(self, client: Any, table_name: str):
        self.client = client
        self.table_name = table_name

    @staticmethod
    def _key(user_id: str, session_id: str) -> dict[str, Any]:
        return {
            "pk": {"S": f"USER#{user_id}"},
            "sk": {"S": f"TRANSCRIPT#{validate_session_id(session_id)}"},
        }

    async def _call(self, operation: str, **kwargs: Any) -> dict[str, Any]:
        """Keep SDK calls off the event loop; a failed condition is returned, not raised."""
        try:
            return await asyncio.to_thread(
                getattr(self.client, operation), TableName=self.table_name, **kwargs
            )
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code == "ConditionalCheckFailedException":
                return {"condition_failed": True}
            raise RepositoryUnavailable("Transcript storage is unavailable") from None
        except BotoCoreError:
            raise RepositoryUnavailable("Transcript storage is unavailable") from None

    async def save(self, user_id: str, session_id: str, transcript: Transcript) -> None:
        """Keep the first transcript; a later save for the same session is a no-op."""
        item = {
            **self._key(user_id, session_id),
            "data": {"S": transcript.model_dump_json()},
        }
        if item_size_bytes(item) > MAX_ITEM_BYTES:
            raise SessionTooLarge("Transcript exceeds 256 KiB")
        # Only while the account is open: a viva concluding while its account
        # is deleted must not leave the child's words behind.
        items = [
            {
                "Put": {
                    "TableName": self.table_name,
                    "Item": item,
                    "ConditionExpression": "attribute_not_exists(pk)",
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
            if cancellation_reasons(error)[:1] == ["ConditionalCheckFailed"]:
                return  # Saved already: the first transcript is kept.
            raise RepositoryUnavailable("Transcript storage is unavailable") from None
        except BotoCoreError:
            raise RepositoryUnavailable("Transcript storage is unavailable") from None

    async def get(self, user_id: str, session_id: str) -> Transcript | None:
        response = await self._call(
            "get_item", Key=self._key(user_id, session_id), ConsistentRead=True
        )
        if "Item" not in response:
            return None
        return Transcript.model_validate_json(response["Item"]["data"]["S"])

    async def delete(self, user_id: str, session_id: str) -> None:
        await self._call("delete_item", Key=self._key(user_id, session_id))
