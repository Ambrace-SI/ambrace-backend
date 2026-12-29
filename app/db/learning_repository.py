"""What each student has shown on each chapter, in the memory table.

    USER#<uid> / LEARN#<subject_id>#<class_level>#<chapter_id>

Every write is a transaction that also checks the sessions table, so nothing
is remembered for a deleted account or from a deleted viva
(app/db/account_fence.py).
"""

import asyncio
import logging
import secrets
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError

from app.db.account_fence import (
    account_open_check,
    cancellation_reasons,
    raise_if_account_closed,
)
from app.db.account_repository import AccountRepository
from app.db.models import utc_now
from app.db.session_repository import RepositoryUnavailable
from app.domain.learning import ChapterLearning, ChapterRef

logger = logging.getLogger(__name__)

# What a record at every cap in app/domain/learning.py must fit in. The caps
# keep it true, and a test holds them to it; it is not checked on each write.
MAX_RECORD_BYTES = 80 * 1024


class LearningConflict(Exception):
    """The record changed since it was read, or is being written right now."""


class SourceGone(Exception):
    """The viva this evidence came from no longer exists."""


def learning_key(user_id: str, chapter: ChapterRef) -> dict[str, Any]:
    return {
        "pk": {"S": f"USER#{user_id}"},
        "sk": {
            "S": f"LEARN#{chapter.subject_id}#{chapter.class_level}#{chapter.chapter_id}"
        },
    }


def _record_key(user_id: str, record: ChapterLearning) -> dict[str, Any]:
    return learning_key(
        user_id,
        ChapterRef(
            subject_id=record.subject_id,
            class_level=record.class_level,
            chapter_id=record.chapter_id,
        ),
    )


def _decode(item: dict[str, Any]) -> ChapterLearning | None:
    """The stored record, or None when it no longer validates."""
    try:
        data = item.get("data", {}).get("S", "")
        record = ChapterLearning.model_validate_json(data)
    except ValidationError:
        logger.warning("event=learner_memory_unreadable")
        return None
    record.revision = int(item["revision"]["N"])
    return record


class LearningRepository:
    def __init__(self, client: Any, table_name: str, sessions_table_name: str) -> None:
        self.client = client
        self.table_name = table_name
        self.sessions_table_name = sessions_table_name

    async def _read(self, operation: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                getattr(self.client, operation), TableName=self.table_name, **kwargs
            )
        except (ClientError, BotoCoreError):
            raise RepositoryUnavailable("Memory storage is unavailable") from None

    async def _write(self, items: list[dict[str, Any]]) -> None:
        """Commit [memory write, account check, optional viva check], in that order."""
        try:
            await asyncio.to_thread(
                self.client.transact_write_items, TransactItems=items
            )
        except ClientError as error:
            raise_if_account_closed(error, 1)
            reasons = cancellation_reasons(error)
            if reasons[:1] == ["ConditionalCheckFailed"]:
                raise LearningConflict from None
            if reasons[2:3] == ["ConditionalCheckFailed"]:
                raise SourceGone from None
            # Another transaction held one of the items: a retry can succeed.
            if "TransactionConflict" in reasons:
                raise LearningConflict from None
            raise RepositoryUnavailable("Memory storage is unavailable") from None
        except BotoCoreError:
            raise RepositoryUnavailable("Memory storage is unavailable") from None

    async def get(
        self, user_id: str, chapter: ChapterRef, *, consistent: bool
    ) -> ChapterLearning | None:
        response = await self._read(
            "get_item", Key=learning_key(user_id, chapter), ConsistentRead=consistent
        )
        item = response.get("Item")
        if item is None:
            return None
        # An unreadable record reads as empty but keeps its revision, so the
        # next save replaces it instead of conflicting forever.
        return _decode(item) or ChapterLearning(
            class_level=chapter.class_level,
            subject_id=chapter.subject_id,
            subject_name="",
            chapter_id=chapter.chapter_id,
            chapter_name="",
            updated_at=utc_now(),
            revision=int(item["revision"]["N"]),
        )

    async def list_for_user(
        self, user_id: str, subject_id: str | None = None
    ) -> list[ChapterLearning]:
        """Every readable record, or one subject's. Eventually consistent."""
        prefix = f"LEARN#{subject_id}#" if subject_id is not None else "LEARN#"
        records: list[ChapterLearning] = []
        start: dict[str, Any] | None = None
        while True:
            response = await self._read(
                "query",
                KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
                ExpressionAttributeValues={
                    ":pk": {"S": f"USER#{user_id}"},
                    ":prefix": {"S": prefix},
                },
                **({"ExclusiveStartKey": start} if start else {}),
            )
            decoded = (_decode(item) for item in response["Items"])
            records.extend(record for record in decoded if record is not None)
            start = response.get("LastEvaluatedKey")
            if not start:
                return records

    async def save(
        self, user_id: str, record: ChapterLearning, *, session_id: str | None
    ) -> None:
        """Write the record if it is unchanged since it was read.

        `session_id` is the viva the new evidence came from; None when the
        write adds no evidence, as when a viva is forgotten.
        """
        # Random, not a counter: a record deleted and created again must not
        # match a writer still holding the old one. Never 0, which means unsaved.
        new_revision = secrets.randbits(63) + 1
        put: dict[str, Any] = {
            "TableName": self.table_name,
            "Item": {
                **_record_key(user_id, record),
                "data": {"S": record.model_dump_json()},
                "revision": {"N": str(new_revision)},
            },
        }
        if record.revision == 0:
            put["ConditionExpression"] = "attribute_not_exists(pk)"
        else:
            put["ConditionExpression"] = "revision = :previous"
            put["ExpressionAttributeValues"] = {
                ":previous": {"N": str(record.revision)}
            }
        items = [{"Put": put}, account_open_check(self.sessions_table_name, user_id)]
        if session_id is not None:
            items.append(
                {
                    "ConditionCheck": {
                        "TableName": self.sessions_table_name,
                        "Key": {
                            "pk": {"S": f"USER#{user_id}"},
                            "sk": {"S": f"SESSION#{session_id}"},
                        },
                        "ConditionExpression": "attribute_exists(pk)",
                    }
                }
            )
        await self._write(items)
        record.revision = new_revision

    async def delete(self, user_id: str, record: ChapterLearning) -> None:
        """Delete the record if it is unchanged since it was read."""
        await self._write(
            [
                {
                    "Delete": {
                        "TableName": self.table_name,
                        "Key": _record_key(user_id, record),
                        "ConditionExpression": "revision = :previous",
                        "ExpressionAttributeValues": {
                            ":previous": {"N": str(record.revision)}
                        },
                    }
                },
                account_open_check(self.sessions_table_name, user_id),
            ]
        )

    async def delete_user(self, user_id: str) -> int:
        """Delete everything remembered about the user; returns how many records."""
        items = AccountRepository(self.client, self.table_name)
        keys = await items.list_user_keys(user_id)
        await items.delete_items(keys)
        return len(keys)
