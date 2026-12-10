"""Verifies a Google ID token, following Google's documented steps
(https://developers.google.com/identity/gsi/web/guides/verify-google-id-token):

1. The signature is checked against Google's public keys, selected by `kid`.
   Only RS256 is accepted.
2. `iss` is accounts.google.com, with or without https://.
3. `aud` is our own Google *web* client: the Android app asks for a token for
   it, so a token made for any other app or website is refused.
4. `exp` is in the future.

On top of Google's list:

5. `azp` is one of our Android clients. Google sets it to the client that
   asked for the token, which is tied to our app id and signing key, so a
   token for our audience that some other app obtained is refused.
6. `email_verified` is true, because accounts are matched by email address.
   Whether that match may be trusted is `GoogleIdentity.owns_mailbox`.
7. The token is recent, and was made for one sign-in: the app asks Google
   for each token with a fresh random `nonce`, which Google copies into it.
   So a token from our app is never one Google had already handed out, and
   it is only accepted for a few minutes. (The nonce's value is not compared
   with anything: there is no earlier request of ours to compare it with.)

That narrows a stolen token's use to minutes; it does not make a token
single-use. Within those minutes, whoever holds it can sign in as that
person, exactly as whoever holds our own tokens can. Refusing a token the
second time would need a record of used tokens that expires, which the
sessions table does not have (infra/app/dynamodb.tf keeps TTL off).

Nothing here is logged: the token and its claims are personal data.
"""

import re
import time
from collections.abc import Collection
from dataclasses import dataclass

import jwt
from jwt import PyJWKClient

GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_ALGORITHMS = ["RS256"]
_REQUIRED_CLAIMS = ["exp", "iat", "iss", "aud", "sub", "email", "nonce"]
_JWKS_TIMEOUT_SECONDS = 3
_JWKS_CACHE_SECONDS = 3600
# The longest a real sign-in takes from Google's sheet to here, with room for
# a slow network. Google's own lifetime is an hour.
MAX_TOKEN_AGE_SECONDS = 300
_CLOCK_SKEW_SECONDS = 30
# What the app sends is 32 random bytes in URL-safe base64 (43 characters).
_NONCE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
# Google's account id: digits only. Checked because it becomes part of a
# Cognito user name.
_SUBJECT = re.compile(r"^[0-9]{1,64}$")
# Deliberately narrow: the address is used as a Cognito sign-in name, so
# quotes, backslashes and spaces must never get through.
_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}$")
_MAX_TOKEN_LENGTH = 4096
_GMAIL_DOMAINS = ("@gmail.com", "@googlemail.com")


@dataclass(frozen=True)
class GoogleIdentity:
    """Who Google says this is. Only ever built from a verified token."""

    subject: str
    email: str
    # Whether Google itself runs this mailbox (Gmail, or a Google Workspace
    # domain). Only then does Google's `email_verified` prove who owns the
    # address today; for any other address it only says somebody once did.
    # https://developers.google.com/identity/gsi/web/guides/verify-google-id-token
    owns_mailbox: bool = False


class GoogleIdTokenVerifier:
    def __init__(self, web_client_id: str, android_client_ids: Collection[str]):
        if not web_client_id or not android_client_ids:
            raise ValueError("Google client ids are required")
        self._web_client_id = web_client_id
        self._android_client_ids = frozenset(android_client_ids)
        self._jwks_client = PyJWKClient(
            GOOGLE_JWKS_URL,
            cache_keys=True,
            lifespan=_JWKS_CACHE_SECONDS,
            timeout=_JWKS_TIMEOUT_SECONDS,
        )

    def verify(self, token: object) -> GoogleIdentity | None:
        """The identity in a valid token, or None. Never raises."""
        if not isinstance(token, str) or not 0 < len(token) <= _MAX_TOKEN_LENGTH:
            return None
        try:
            signing_key = self._jwks_client.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=_ALGORITHMS,
                audience=self._web_client_id,
                leeway=_CLOCK_SKEW_SECONDS,
                options={"require": _REQUIRED_CLAIMS},
            )
        except jwt.PyJWTError:
            # Bad signature, expiry, wrong audience, missing claims, an
            # unknown key or a failed key download.
            return None

        if claims.get("iss") not in _ISSUERS:
            return None
        if claims.get("azp") not in self._android_client_ids:
            return None
        if claims.get("email_verified") is not True:
            return None
        issued_at = claims.get("iat")
        if (
            not isinstance(issued_at, int)
            or time.time() - issued_at > MAX_TOKEN_AGE_SECONDS + _CLOCK_SKEW_SECONDS
        ):
            return None

        nonce = claims.get("nonce")
        if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            return None

        subject, email = claims.get("sub"), claims.get("email")
        if not isinstance(subject, str) or not _SUBJECT.fullmatch(subject):
            return None
        if not isinstance(email, str) or not _EMAIL.fullmatch(email):
            return None
        email = email.lower()
        hosted_domain = claims.get("hd")
        return GoogleIdentity(
            subject=subject,
            email=email,
            owns_mailbox=email.endswith(_GMAIL_DOMAINS)
            # A Workspace domain counts only for an address in that domain.
            or (
                isinstance(hosted_domain, str)
                and bool(hosted_domain)
                and email.endswith("@" + hosted_domain.lower())
            ),
        )
