"""Cognito custom sign-in triggers: a Google ID token in, Ambrace tokens out.

Cognito calls this Lambda three times during one sign-in from the Android app
(https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-challenge.html):

1. Define: "what happens next?" First a single challenge, then tokens if and
   only if that one challenge was answered correctly. One attempt per sign-in.
2. Create: the challenge itself. It carries no secret; the answer is the
   Google ID token.
3. Verify: is the answer a valid Google ID token (id_token.py), and does it
   belong to the very user being signed in?

Step 3 is the whole security of the flow. The user is matched by Google's
account id (`sub`), never by email, as Google asks:

* a Google user made by a web sign-in is named "google_<sub>";
* any other user must have that Google account linked to it, which Cognito
  records in the user's `identities`.

Only a user in normal standing is signed in: one whose password must still
be set or reset, or whose email was never confirmed, is refused here even if
the API was wrong about it. Anything unexpected refuses the sign-in. Nothing personal is logged.

Configuration (environment, set by Terraform; all public identifiers):
  GOOGLE_OAUTH_WEB_CLIENT_ID, GOOGLE_ANDROID_CLIENT_IDS (comma-separated).

Only the mobile app client allows this flow at all (ALLOW_CUSTOM_AUTH in
infra/app/cognito.tf); the web client never reaches these triggers.
"""

import logging
import os
from functools import lru_cache
from typing import Any

from app.google_sign_in.id_token import GoogleIdentity, GoogleIdTokenVerifier
from app.google_sign_in.identities import GOOGLE_PROVIDER, linked_google_subjects

logger = logging.getLogger()
logger.setLevel(logging.INFO)

CHALLENGE = "CUSTOM_CHALLENGE"
# An email/password user who has finished signing up, and a Google web user.
_SIGN_IN_STATUSES = ("CONFIRMED", "EXTERNAL_PROVIDER")


def _client_ids(raw: str) -> frozenset[str]:
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


@lru_cache(maxsize=1)
def _verifier() -> GoogleIdTokenVerifier | None:
    web_client_id = os.environ.get("GOOGLE_OAUTH_WEB_CLIENT_ID", "").strip()
    android_client_ids = _client_ids(os.environ.get("GOOGLE_ANDROID_CLIENT_IDS", ""))
    if not web_client_id or not android_client_ids:
        return None
    return GoogleIdTokenVerifier(web_client_id, android_client_ids)


def _define(event: dict[str, Any]) -> None:
    request, response = event["request"], event["response"]
    session = request.get("session") or []
    response["issueTokens"] = False
    response["failAuthentication"] = True
    # An unknown user gets the same challenge as a real one, and fails it at
    # the verify step: the answer here must not reveal who has an account.
    if not session:
        response["challengeName"] = CHALLENGE
        response["failAuthentication"] = False
    elif (
        len(session) == 1
        and session[0].get("challengeName") == CHALLENGE
        and session[0].get("challengeResult") is True
    ):
        response["issueTokens"] = True
        response["failAuthentication"] = False


def _create(event: dict[str, Any]) -> None:
    response = event["response"]
    response["publicChallengeParameters"] = {"answer": "google_id_token"}
    response["privateChallengeParameters"] = {}
    response["challengeMetadata"] = "GOOGLE_ID_TOKEN"


def belongs_to_user(identity: GoogleIdentity, event: dict[str, Any]) -> bool:
    """Whether the Google account is the user Cognito is signing in."""
    username = event.get("userName")
    if (
        isinstance(username, str)
        and username.lower() == f"{GOOGLE_PROVIDER}_{identity.subject}".lower()
    ):
        return True
    attributes = event["request"].get("userAttributes") or {}
    return identity.subject in linked_google_subjects(attributes.get("identities"))


def _verify(event: dict[str, Any]) -> None:
    request, response = event["request"], event["response"]
    response["answerCorrect"] = False
    verifier = _verifier()
    if verifier is None:
        logger.error("event=google_sign_in_refused reason=not_configured")
        return
    if request.get("userNotFound"):
        logger.info("event=google_sign_in_refused reason=unknown_user")
        return
    attributes = request.get("userAttributes") or {}
    if attributes.get("cognito:user_status") not in _SIGN_IN_STATUSES:
        logger.info("event=google_sign_in_refused reason=user_status")
        return
    identity = verifier.verify(request.get("challengeAnswer"))
    if identity is None:
        logger.info("event=google_sign_in_refused reason=token")
        return
    if not belongs_to_user(identity, event):
        logger.info("event=google_sign_in_refused reason=other_user")
        return
    response["answerCorrect"] = True
    logger.info("event=google_sign_in_verified")


_HANDLERS = {
    "DefineAuthChallenge_Authentication": _define,
    "CreateAuthChallenge_Authentication": _create,
    "VerifyAuthChallengeResponse_Authentication": _verify,
}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Entry point. Cognito expects the same event back, with `response` set."""
    handle = _HANDLERS.get(event.get("triggerSource", ""))
    if handle is None:
        # Not one of ours: raising makes Cognito refuse the request.
        raise ValueError("Unsupported trigger")
    handle(event)
    return event
