"""Native Google sign-in, step one: which Cognito user is this Google account?

The Android app sends the Google ID token it got from the phone's account
sheet. This service checks it and answers with the Cognito user name to sign
in as; the app then signs in through Cognito's custom flow, where the token
is checked again (app/google_sign_in/triggers.py) before any Ambrace token is
issued. So nothing here grants access: it only prepares the user.

One person, one account:

* The Google account already has its own user (first used on the web): that
  user, unchanged.
* An email/password user has the same verified address: Google is linked to
  it, so Google on the web and on the phone both reach that account.
* Nobody has the address: a new user is created and Google linked to it.

An account is matched by email only when both sides have proved the address:
Cognito by a code, and Google as the mailbox's own provider (Gmail or a
Google Workspace domain). For any other address Google's word is too old to
trust, so that person is asked to use their email and password. A sign-up that never confirmed its email is not an account yet;
it is removed, because whoever started it may not own the address and must
not be left holding a working password.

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


class GoogleSignInNotPossible(Exception):
    """This Google account cannot be matched to an Ambrace account safely.

    The person signs in with their email and password instead. Deliberately
    one answer for every reason, so it says nothing about the account.
    """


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

        google_username = await self.directory.google_username(identity.subject)
        if google_username:
            return self._done("google_user", google_username)

        # Twice at most: the second pass is for an address taken between the
        # search and the create (two phones, or a double tap).
        for _ in range(2):
            user = await self.directory.password_user_with_email(identity.email)
            if user and identity.subject in user.google_subjects:
                return self._done("linked_before", user.username)
            if not identity.owns_mailbox:
                # Google cannot vouch for who holds this address today, so it
                # is never matched to an account by email.
                raise self._not_possible("mailbox_not_googles")
            if user is None:
                username = await self.directory.create_user(identity.email)
                if username is None:
                    continue
                return await self._link("created", username, identity, made_here=True)
            return await self._use_existing(user, identity)
        raise UserDirectoryUnavailable("AddressKeptChanging", True)

    async def _use_existing(self, user: DirectoryUser, identity: GoogleIdentity) -> str:
        # Neither has ever signed in: a sign-up whose code was never entered
        # (whoever started it may not own the address), or a user this
        # service made and could not finish. Start again from nothing.
        if user.status in ("UNCONFIRMED", "FORCE_CHANGE_PASSWORD"):
            await self.directory.delete_user(user.username)
            username = await self.directory.create_user(identity.email)
            if username is None:
                raise UserDirectoryUnavailable("AddressKeptChanging", True)
            return await self._link(
                "replaced_unconfirmed", username, identity, made_here=True
            )
        if (
            user.status != "CONFIRMED"
            or not user.enabled
            or not user.email_verified
            or user.google_subjects
        ):
            # Switched off, waiting for a password reset, an address Cognito
            # never checked, or already tied to a different Google account.
            raise self._not_possible("not_linkable")
        return await self._link("linked", user.username, identity, made_here=False)

    async def _link(
        self, outcome: str, username: str, identity: GoogleIdentity, *, made_here: bool
    ) -> str:
        if await self.directory.link_google(username, identity.subject):
            return self._done(outcome, username)
        # Refused: the Google account got its own user in the meantime (a web
        # sign-in racing this one). A user made a moment ago for this sign-in
        # must not be left behind holding the address.
        if made_here:
            await self.directory.delete_user(username)
        google_username = await self.directory.google_username(identity.subject)
        if google_username:
            return self._done("google_user", google_username)
        raise UserDirectoryUnavailable("LinkRefused", False)

    @staticmethod
    def _done(outcome: str, username: str) -> str:
        logger.info("event=google_sign_in_routed outcome=%s", outcome)
        return username

    @staticmethod
    def _not_possible(reason: str) -> GoogleSignInNotPossible:
        logger.info("event=google_sign_in_routed outcome=%s", reason)
        return GoogleSignInNotPossible(reason)
