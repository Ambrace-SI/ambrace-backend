"""Cognito pre sign-up trigger: one person, one account, on the web too.

The first time a Google account signs in through Cognito's hosted page (the
web app's "Continue with Google"), Cognito is about to make a new user for it.
It asks this Lambda first. If an email/password user already has the same
address, Google is linked to that user here, so the person keeps their one
account and its history (AMBRACE-118). The Android app does the same in the
API (app/services/google_sign_in_service.py); the rules below match it.

Linked only when all of this holds:

* Google says the address is verified, and it is a Gmail address. Then Google
  itself runs the mailbox and its word is current. For any other address
  Google checked it once, long ago, and this event does not carry the claim
  (`hd`) that would show a Google Workspace domain, so those are left alone.
* The existing user confirmed the address with a code, is enabled, and has no
  Google account linked yet.

Everything else goes ahead exactly as before this trigger existed: Cognito
makes the Google user. Email/password sign-ups pass straight through.

Once an account is found that should be linked, the sign-up only goes ahead
if the link was made. If Cognito says no to the link (another sign-in linked
it a moment ago, or something is set up wrong) the attempt is refused, never
turned into a second user.

Cognito's known behaviour after a link made here: that one sign-in ends in an
error ("Already found an entry for username") and the next one signs in to
the linked account. So the person sees a failed sign-in once, unless the web
app starts it again for them.

If Cognito cannot be asked (busy, or this function's permissions are wrong)
the sign-up is refused, because a second user made now could not be merged
later; the person tries again, and the fault shows instead of hiding as
duplicate accounts. Nothing personal is logged.

The event is trusted because Cognito built it. Only Cognito may invoke this
function (infra/app/google_web_link.tf); nobody else should be given
lambda:InvokeFunction on it.
"""

import logging
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.google_sign_in.identities import GOOGLE_PROVIDER, linked_google_subjects

logger = logging.getLogger()
logger.setLevel(logging.INFO)

EXTERNAL_SIGN_UP = "PreSignUp_ExternalProvider"
# Addresses whose mailbox Google itself runs.
_GOOGLE_MAIL_DOMAINS = ("@gmail.com", "@googlemail.com")


class TryAgain(Exception):
    """Cognito could not be asked. Raising refuses this sign-up attempt."""


@lru_cache(maxsize=1)
def _cognito() -> Any:
    # Cognito waits five seconds for a trigger: two calls of at most two
    # seconds each leave room to answer.
    return boto3.client(
        "cognito-idp",
        config=Config(
            connect_timeout=1, read_timeout=1, retries={"total_max_attempts": 1}
        ),
    )


def _call(
    operation: str, *, none_on: str = "", **arguments: Any
) -> dict[str, Any] | None:
    """One Cognito call. None for the answer `none_on`; any other failure
    refuses the attempt."""
    try:
        return getattr(_cognito(), operation)(**arguments)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "Unknown")
        if code == none_on:
            return None
        logger.error("event=google_web_link outcome=error code=%s", code)
        raise TryAgain(code) from None
    except BotoCoreError as error:
        code = type(error).__name__
        logger.error("event=google_web_link outcome=error code=%s", code)
        raise TryAgain(code) from None


def _google_subject(username: object) -> str:
    """The Google account id in a user name like "google_<id>", or ""."""
    if not isinstance(username, str):
        return ""
    provider, _, subject = username.partition("_")
    is_google = provider.lower() == GOOGLE_PROVIDER.lower()
    return subject if is_google and subject.isdigit() else ""


def _trusted_email(attributes: dict[str, Any]) -> str:
    """The address, when Google's word for it can be trusted today, or ""."""
    email = str(attributes.get("email") or "").strip().lower()
    verified = str(attributes.get("email_verified") or "").lower() == "true"
    return email if verified and email.endswith(_GOOGLE_MAIL_DOMAINS) else ""


def _may_link(user: dict[str, Any], email: str) -> bool:
    attributes = {a["Name"]: a.get("Value", "") for a in user.get("UserAttributes", [])}
    return (
        user.get("Enabled") is True
        and user.get("UserStatus") == "CONFIRMED"
        and attributes.get("email_verified") == "true"
        # The user found must be the one whose address this is.
        and attributes.get("email", "").lower() == email
        and not linked_google_subjects(attributes.get("identities"))
    )


def _link(event: dict[str, Any]) -> str:
    subject = _google_subject(event.get("userName"))
    if not subject:
        return "not_google"
    request = event.get("request") or {}
    email = _trusted_email(request.get("userAttributes") or {})
    pool = event.get("userPoolId")
    if not email or not pool:
        return "email_not_trusted"
    # The address is the sign-in name, so at most one user has it.
    user = _call(
        "admin_get_user",
        none_on="UserNotFoundException",
        UserPoolId=pool,
        Username=email,
    )
    if user is None:
        return "no_account"
    if not _may_link(user, email):
        return "not_linkable"
    _call(
        "admin_link_provider_for_user",
        UserPoolId=pool,
        DestinationUser={
            "ProviderName": "Cognito",
            "ProviderAttributeValue": user["Username"],
        },
        SourceUser={
            "ProviderName": GOOGLE_PROVIDER,
            "ProviderAttributeName": "Cognito_Subject",
            "ProviderAttributeValue": subject,
        },
    )
    return "linked"


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Entry point. Returning the event lets the sign-up go ahead."""
    if event.get("triggerSource") == EXTERNAL_SIGN_UP:
        logger.info("event=google_web_link outcome=%s", _link(event))
    return event
