"""Native Google sign-in, step one: which Cognito user is this Google account?

The Android app sends the Google ID token it got from the phone's account
sheet. This service checks it and answers with the Cognito user name to sign
in as; the app then signs in through Cognito's custom flow, where the token
is checked again (app/google_sign_in/triggers.py) before any Ambrace token is
issued. So nothing here grants access: it only prepares the user.

One person, one account:

* The Google account already has its own user (first used on the web): that
  user, found by Google's account id and never by email.
* An email/password user has the same verified address: Google is linked to
  it, so Google on the web and on the phone both reach that account.
* Nobody has the address: a new user is created and Google linked to it.

An account is matched by email only when both sides have proved the address:
Cognito by a code, and Google as the mailbox's own provider (Gmail or a
Google Workspace domain). For any other address Google's word is too old to
trust. An account that is switched off, never confirmed its email, waits for
a password reset, or belongs to a different Google account is left exactly
as it is, and the person is asked to use their email and password.

Nothing here deletes or replaces a user. Every step can be repeated, by this
request or by another one running at the same moment, and ends in the same
place: making a user that exists, setting a password nobody knows on a user
that has none yet, and linking an account that is linked are all harmless.
So a sign-in that failed half way is finished by the next one.

No email address, name or token is logged.
"""

import asyncio
import logging

from app.core.auth.cognito_admin import (
    CognitoUserDirectory,
    DirectoryUser,
    UserDirectoryUnavailable,
)
from app.google_sign_in.id_token import GoogleIdentity, GoogleIdTokenVerifier

logger = logging.getLogger(__name__)

# A user made by AdminCreateUser that has no password of its own yet. Nothing
# but this service makes one, and it suppresses the invitation, so nobody holds
# the temporary password: it is a sign-in here that stopped half way, and the
# next one must finish it (the Google flow refuses a user in this state).
#
# The one exception is a user an operator invites by hand in the console. If
# that person uses Google before the password from their invitation, the
# invitation stops working and "Forgot password" gives them a password again.
# Only the owner of the mailbox can cause that, and only to themselves.
_UNFINISHED = "FORCE_CHANGE_PASSWORD"


class GoogleSignInNotPossible(Exception):
    """This Google account cannot be matched to an Ambrace account safely.

    The person signs in with their email and password instead. Deliberately
    one answer for every reason, so it says nothing about the account.
    """


def _may_use_google(user: DirectoryUser, subject: str) -> bool:
    if not user.enabled or user.status not in ("CONFIRMED", _UNFINISHED):
        return False
    if subject in user.google_subjects:
        return True
    # Not linked yet: only an address Cognito has checked, on an account no
    # other Google account already signs in to.
    return user.email_verified and not user.google_subjects


class GoogleSignInService:
    def __init__(
        self, verifier: GoogleIdTokenVerifier, directory: CognitoUserDirectory
    ):
        self.verifier = verifier
        self.directory = directory

    async def username_for(self, id_token: str) -> str | None:
        """The Cognito user to sign in as, or None when the token is not a
        valid one of ours. Raises GoogleSignInNotPossible."""
        # Key download and signature check block; keep them off the event loop.
        identity = await asyncio.to_thread(self.verifier.verify, id_token)
        if identity is None:
            return None

        own_user = await self.directory.google_user(identity.subject)
        if own_user:
            return self._done("google_user", own_user.username)

        outcome = "linked"
        user = await self.directory.user_with_email(identity.email)
        if user and identity.subject in user.google_subjects:
            outcome = "linked_before"
        elif not identity.owns_mailbox:
            # Google cannot vouch for who holds this address today, so it is
            # never matched to an account by email, nor given a new one.
            raise self._not_possible("mailbox_not_googles")
        elif user is None:
            outcome = "created"
            # Taken a moment ago (two phones, or a double tap): use that one.
            user = await self.directory.create_user(
                identity.email
            ) or await self.directory.user_with_email(identity.email)
            if user is None:
                raise UserDirectoryUnavailable("UserNotFoundException", True)

        if not _may_use_google(user, identity.subject):
            raise self._not_possible("not_linkable")
        if user.status == _UNFINISHED:
            # Before linking: if the link is then refused, what is left is an
            # ordinary account its owner can reach with "Forgot password".
            await self.directory.set_unknown_password(user.username)
        if identity.subject in user.google_subjects:
            return self._done(outcome, user.username)
        return await self._link(outcome, user.username, identity)

    async def _link(self, outcome: str, username: str, identity: GoogleIdentity) -> str:
        if await self.directory.link_google(username, identity.subject):
            return self._done(outcome, username)
        # Refused, and Cognito does not say why. Read what is true now.
        # A web sign-in racing this one gave the Google account its own user:
        own_user = await self.directory.google_user(identity.subject)
        if own_user:
            return self._done("google_user", own_user.username)
        # Another request for the same person linked it first:
        user = await self.directory.user_with_email(identity.email)
        if user and identity.subject in user.google_subjects:
            return self._done("linked_before", user.username)
        # Linked to some other account (the Google address was changed, say),
        # or the pool's Google provider is misconfigured. Worth a look either
        # way: the user prepared above stays, unlinked.
        logger.warning("event=google_sign_in_link_refused")
        raise GoogleSignInNotPossible("link_refused")

    @staticmethod
    def _done(outcome: str, username: str) -> str:
        logger.info("event=google_sign_in_routed outcome=%s", outcome)
        return username

    @staticmethod
    def _not_possible(reason: str) -> GoogleSignInNotPossible:
        logger.info("event=google_sign_in_routed outcome=%s", reason)
        return GoogleSignInNotPossible(reason)
