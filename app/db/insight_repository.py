"""The saved class insight for one set viva.

    GROUP#<gid> / INSIGHT#<aid>

One item per viva, overwritten on refresh. Students are stored by id, not
name, so a renamed student reads correctly. Deleting the viva or the group
removes it (see AssignmentRepository and GroupRepository).
"""

import asyncio
import datetime
import logging
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ValidationError

from app.db.account_fence import cancellation_reasons
from app.db.group_repository import GroupNotFound, group_exists_check
from app.db.session_repository import RepositoryUnavailable

logger = logging.getLogger(__name__)


class StoredTheme(BaseModel):
    point: str
    student_ids: list[str]
    misconception: str | None = None


class StoredSupport(BaseModel):
    student_id: str
    reason: str


class StoredSuggestion(BaseModel):
    action: str
    addresses: str | None = None


class StoredInsight(BaseModel):
    assignment_id: str
    overview: str
    strengths: list[StoredTheme]
    gaps: list[StoredTheme]
    students_to_support: list[StoredSupport]
    suggestions: list[StoredSuggestion]
    coverage_note: str
    # Which generator (model + prompt version) wrote it, for comparing experiments.
    generator_id: str
    # The results it was built from: new ones since then make it out of date.
    source_session_ids: list[str]
    generated_at: datetime.datetime


class InsightSourcesChanged(Exception):
    """A result was removed, or the viva deleted, while the insight was built."""


def insight_key(group_id: str, assignment_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"GROUP#{group_id}"}, "sk": {"S": f"INSIGHT#{assignment_id}"}}


class InsightRepository:
    def __init__(self, client: Any, table_name: str):
        self.client = client
        self.table_name = table_name

    async def _call(self, operation: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(getattr(self.client, operation), **kwargs)
        except (ClientError, BotoCoreError):
            raise RepositoryUnavailable("Insight storage is unavailable") from None

    async def get(self, group_id: str, assignment_id: str) -> StoredInsight | None:
        response = await self._call(
            "get_item",
            TableName=self.table_name,
            Key=insight_key(group_id, assignment_id),
            ConsistentRead=True,
        )
        if "Item" not in response:
            return None
        try:
            return StoredInsight.model_validate_json(response["Item"]["data"]["S"])
        except ValidationError:
            # A cache, not a record: one saved before a shape change is simply
            # written again, rather than failing every read of the viva.
            logger.warning(
                "event=class_insight_unreadable assignment=%s", assignment_id
            )
            return None

    async def save(
        self, group_id: str, insight: StoredInsight, *, result_removals: int
    ) -> None:
        """Save only if what it was built from is still there.

        `result_removals` is the assignment's removal count as read before the
        results were (Assignment.result_removals). Building an insight takes a
        model call of several seconds. If a result was removed meanwhile (its
        student deleted their account), the insight may describe them, so it
        is refused. So it is if the group or the viva went.
        """
        if result_removals:
            unchanged = "result_removals = :seen"
            values = {":seen": {"N": str(result_removals)}}
        else:
            unchanged = "attribute_exists(pk) AND attribute_not_exists(result_removals)"
            values = {}
        check: dict[str, Any] = {
            "TableName": self.table_name,
            "Key": {
                "pk": {"S": f"GROUP#{group_id}"},
                "sk": {"S": f"ASSIGN#{insight.assignment_id}"},
            },
            "ConditionExpression": unchanged,
        }
        if values:
            check["ExpressionAttributeValues"] = values
        items = [
            {
                "Put": {
                    "TableName": self.table_name,
                    "Item": {
                        **insight_key(group_id, insight.assignment_id),
                        "data": {"S": insight.model_dump_json()},
                    },
                }
            },
            group_exists_check(self.table_name, group_id),
            {"ConditionCheck": check},
        ]
        try:
            await asyncio.to_thread(
                self.client.transact_write_items, TransactItems=items
            )
        except ClientError as error:
            reasons = cancellation_reasons(error)
            if reasons[1:2] == ["ConditionalCheckFailed"]:
                raise GroupNotFound from None
            if reasons[2:3] == ["ConditionalCheckFailed"]:
                raise InsightSourcesChanged from None
            raise RepositoryUnavailable("Insight storage is unavailable") from None
        except BotoCoreError:
            raise RepositoryUnavailable("Insight storage is unavailable") from None
