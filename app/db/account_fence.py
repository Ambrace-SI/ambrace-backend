"""The write fence that keeps a deleted account deleted.

Deleting an account writes DELETED#<sha256(uid)> before anything else
(app/db/account_repository.py). A request that passed the deleted-account check
just before that can still be running. Any write of such a request that would
create an item for the user does so in a transaction that also checks this
item is absent. A condition is checked with a strongly consistent read when
the transaction commits, so once the account is marked deleted no such write
can land, however long the request ran.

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
