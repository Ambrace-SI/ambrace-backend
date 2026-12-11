"""Reports of something Ambrace said, kept beside the viva they are about.

    USER#<uid> / FLAG#<sid>#<time>#<random>   one report (AMBRACE-114)

A report points at its session and never copies the conversation: whoever
reviews it reads the session and its transcript (USER#<uid> / TRANSCRIPT#<sid>)
from the same partition. Kept under the student, so deleting the account
deletes their reports with everything else (AMBRACE-109), and written only
while the account is open and the session exists.

To find reports, query a student's partition for `begins_with(sk, "FLAG#")`,
or, at today's size, scan the table for the same prefix. The log line each
report writes names its session (app/services/content_report_service.py).
"""

import asyncio
import datetime
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError

from app.db.account_fence import (
    account_open_check,
    cancellation_reasons,
    raise_if_account_closed,
)
from app.db.session_repository import (
    RepositoryUnavailable,
    SessionNotFound,
    validate_session_id,
)

# Enough for a student to report several moments of one viva; more than this
# is a stuck button or a flood, and the reports already kept say enough.
MAX_REPORTS_PER_SESSION = 5

Reason = Literal["wrong", "inappropriate", "unsafe", "other"]
Where = Literal["live", "report"]


class TooManyReports(Exception):
    """This session already holds MAX_REPORTS_PER_SESSION reports."""


@dataclass(frozen=True)
class ContentReport:
    user_id: str
    session_id: str
    reason: Reason
    where: Where
    created_at: datetime.datetime
    note: str | None = None
    # Seconds into the viva, when it was reported from the live screen.
    at_seconds: int | None = None


class ContentReportRepository:
    def __init__(self, client: Any, table_name: str):
        self.client = client
        self.table_name = table_name

    @staticmethod
    def _prefix(session_id: str) -> str:
        return f"FLAG#{validate_session_id(session_id)}#"

    async def count_for_session(self, user_id: str, session_id: str) -> int:
        """At most MAX_REPORTS_PER_SESSION + 1 are counted: enough to decide."""
        try:
            response = await asyncio.to_thread(
                self.client.query,
                TableName=self.table_name,
                KeyConditionExpression="pk = :pk AND begins_with(sk, :flags)",
                ExpressionAttributeValues={
                    ":pk": {"S": f"USER#{user_id}"},
                    ":flags": {"S": self._prefix(session_id)},
                },
                Select="COUNT",
                Limit=MAX_REPORTS_PER_SESSION + 1,
                ConsistentRead=True,
            )
        except (ClientError, BotoCoreError):
            raise RepositoryUnavailable("Report storage is unavailable") from None
        return int(response.get("Count", 0))

    async def save(self, report: ContentReport) -> None:
        """Write the report only if the session is the student's and the account is open.

        One transaction, so a report can never point at a session the student
        does not own, or outlive an account deleted while it was being sent.
        """
        stamp = f"{report.created_at.astimezone(datetime.UTC):%Y%m%d%H%M%S%f}"
        item: dict[str, Any] = {
            "pk": {"S": f"USER#{report.user_id}"},
            "sk": {"S": f"{self._prefix(report.session_id)}{stamp}#{uuid4().hex[:8]}"},
            "session_id": {"S": report.session_id},
            "reason": {"S": report.reason},
            "where": {"S": report.where},
            "created_at": {"S": report.created_at.isoformat()},
        }
        if report.note:
            item["note"] = {"S": report.note}
        if report.at_seconds is not None:
            item["at_seconds"] = {"N": str(report.at_seconds)}
        transaction = [
            {
                "Put": {
                    "TableName": self.table_name,
                    "Item": item,
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            },
            {
                "ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {
                        "pk": {"S": f"USER#{report.user_id}"},
                        "sk": {"S": f"SESSION#{report.session_id}"},
                    },
                    "ConditionExpression": "attribute_exists(pk)",
                }
            },
            account_open_check(self.table_name, report.user_id),
        ]
        try:
            await asyncio.to_thread(
                self.client.transact_write_items, TransactItems=transaction
            )
        except ClientError as error:
            raise_if_account_closed(error, 2)
            reasons = cancellation_reasons(error)
            if len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed":
                # Missing and someone else's look the same.
                raise SessionNotFound("Session not found") from None
            raise RepositoryUnavailable("Report storage is unavailable") from None
        except BotoCoreError:
            raise RepositoryUnavailable("Report storage is unavailable") from None
