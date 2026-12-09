"""The write fence that keeps a deleted account deleted.

Deleting an account writes DELETED#<sha256(uid)> before anything else
(app/db/account_repository.py), then deletes the user's data. A request that
passed the deleted-account check just before that can still be running, and
on Lambda it can even be paused and finish later. So no write may depend on
timing: each one that could leave the user's data behind carries a condition
that DynamoDB checks, strongly consistently, when it commits.

- The user's own items (profile, a viva, its transcript, a membership, a group
  they create, a finished set viva): the transaction also checks that the
  DELETED# item is absent (account_open_check, below).
- Copies in someone else's group (roster entry, result): written in those
  same fenced transactions.
- What is derived from many students (the class insight): checked against
  the results it was built from (InsightRepository.save).

Kept apart from the repositories so each of them can use it without importing
the others.
"""

import hashlib
from typing import Any

ACCOUNT_OPEN = "attribute_not_exists(pk)"


class AccountClosed(Exception):
    """The account was deleted while this request was running."""


def deleted_account_key(user_id: str) -> dict[str, Any]:
    # A hash, so the item holds nothing that identifies the person.
    digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    return {"pk": {"S": f"DELETED#{digest}"}, "sk": {"S": "DELETED"}}


def account_open_check(table_name: str, user_id: str) -> dict[str, Any]:
    """A transaction item that fails once the account is marked deleted."""
    return {
        "ConditionCheck": {
            "TableName": table_name,
            "Key": deleted_account_key(user_id),
            "ConditionExpression": ACCOUNT_OPEN,
        }
    }


def cancellation_reasons(error: Any) -> list[str]:
    """The per-item reasons of a cancelled transaction (a botocore ClientError)."""
    return [
        reason.get("Code", "")
        for reason in error.response.get("CancellationReasons", [])
    ]


def is_transaction_cancelled(error: Any) -> bool:
    return error.response.get("Error", {}).get("Code") == "TransactionCanceledException"


def raise_if_account_closed(error: Any, check_index: int) -> None:
    """Raise AccountClosed when the account check at `check_index` failed.

    Call from the ClientError handler of a transaction that includes
    `account_open_check`; any other failure is left for the caller.
    """
    if not is_transaction_cancelled(error):
        return
    reasons = cancellation_reasons(error)
    if check_index < len(reasons) and reasons[check_index] == "ConditionalCheckFailed":
        raise AccountClosed from None
