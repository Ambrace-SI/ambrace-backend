"""Google ID token verification, with locally signed tokens (no network)."""

import time

import jwt
import pytest

from app.google_sign_in.id_token import (
    MAX_TOKEN_AGE_SECONDS,
    GoogleIdentity,
    GoogleIdTokenVerifier,
)
from tests.google_tokens import (
    ANDROID_CLIENT_ID,
    EMAIL,
    OTHER_KEY,
    SUBJECT,
    WEB_CLIENT_ID,
    google_token,
    make_verifier,
)


@pytest.fixture
def verifier(monkeypatch):
    return make_verifier(monkeypatch)


def test_a_valid_token_yields_the_google_account(verifier):
    assert verifier.verify(google_token()) == GoogleIdentity(SUBJECT, EMAIL, True)


def test_both_issuer_spellings_are_accepted(verifier):
    assert verifier.verify(google_token(iss="accounts.google.com")) is not None


def test_the_email_is_lower_cased(verifier):
    identity = verifier.verify(google_token(email="Asha@Gmail.com"))
    assert identity is not None and identity.email == EMAIL


@pytest.mark.parametrize(
    "claims, owns_mailbox",
    [
        ({"email": "asha@gmail.com"}, True),
        ({"email": "asha@googlemail.com"}, True),
        ({"email": "asha@school.example", "hd": "school.example"}, True),
        # A Google account on somebody else's mail service.
        ({"email": "asha@school.example"}, False),
        ({"email": "asha@notgmail.com"}, False),
        ({"email": "asha@gmail.com.example"}, False),
        ({"email": "asha@school.example", "hd": ""}, False),
        ({"email": "asha@school.example", "hd": "other.example"}, False),
        ({"email": "asha@school.example", "hd": "chool.example"}, False),
        ({"email": "asha@school.example", "hd": 7}, False),
    ],
)
def test_google_vouches_only_for_mailboxes_it_runs(verifier, claims, owns_mailbox):
    identity = verifier.verify(google_token(**claims))
    assert identity is not None and identity.owns_mailbox is owns_mailbox


@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://accounts.example.com"},
        {"aud": "someone-else.apps.googleusercontent.com"},
        {"azp": "another-app.apps.googleusercontent.com"},
        {"azp": None},
        # The web client itself asking (a website's token) is not the app.
        {"azp": WEB_CLIENT_ID},
        {"email_verified": False},
        {"email_verified": "true"},
        {"email_verified": None},
        {"exp": int(time.time()) - 120},
        {"iat": int(time.time()) - MAX_TOKEN_AGE_SECONDS - 120},
        {"iat": None},
        # Issued "in the future": not a token Google made just now.
        {"iat": int(time.time()) + 600},
        # No nonce: not a token our app asked for, perhaps one Google had cached.
        {"nonce": None},
        {"nonce": ""},
        {"nonce": "short"},
        {"nonce": "has spaces and is long enough to pass a length check"},
        {"nonce": 12345678901234567890123456789012},
        {"sub": None},
        {"sub": "not-a-google-id"},
        {"sub": "1234 or 1=1"},
        {"email": None},
        {"email": 'a"b@example.com'},
        {"email": "a b@example.com"},
        {"email": "a\\b@example.com"},
        {"email": "no-at-sign"},
    ],
    ids=lambda o: "-".join(f"{k}={v}" for k, v in o.items())[:40],
)
def test_a_token_that_fails_any_check_is_refused(verifier, overrides):
    assert verifier.verify(google_token(**overrides)) is None


def test_a_token_signed_by_someone_else_is_refused(verifier):
    assert verifier.verify(google_token(key=OTHER_KEY)) is None


def test_an_unsigned_token_is_refused(verifier):
    unsigned = jwt.encode({"sub": SUBJECT}, key="", algorithm="none")
    assert verifier.verify(unsigned) is None


@pytest.mark.parametrize("junk", [None, "", 7, {"a": 1}, "not.a.token", "x" * 5000])
def test_junk_is_refused_without_raising(verifier, junk):
    assert verifier.verify(junk) is None


def test_a_failed_key_download_refuses_the_token(monkeypatch):
    verifier = GoogleIdTokenVerifier(WEB_CLIENT_ID, [ANDROID_CLIENT_ID])

    def unreachable(token):
        raise jwt.PyJWKClientError("no network")

    monkeypatch.setattr(verifier._jwks_client, "get_signing_key_from_jwt", unreachable)
    assert verifier.verify(google_token()) is None


@pytest.mark.parametrize(
    "web, android", [("", [ANDROID_CLIENT_ID]), (WEB_CLIENT_ID, [])]
)
def test_a_verifier_cannot_be_built_without_client_ids(web, android):
    with pytest.raises(ValueError):
        GoogleIdTokenVerifier(web, android)
