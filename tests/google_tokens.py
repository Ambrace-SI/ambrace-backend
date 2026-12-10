"""Locally signed stand-ins for Google ID tokens (no network)."""

import time
from types import SimpleNamespace

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from app.google_sign_in.id_token import GoogleIdTokenVerifier

WEB_CLIENT_ID = "web-client.apps.googleusercontent.com"
ANDROID_CLIENT_ID = "android-client.apps.googleusercontent.com"
SUBJECT = "118234567890123456789"
EMAIL = "asha@gmail.com"
# What the app sends: 32 random bytes in URL-safe base64.
NONCE = "pZ3nq8uK1x0dVbY7mC2sT5wEo4hJrG6aLfN9iQyXtU0"

GOOGLE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def google_token(key=GOOGLE_KEY, **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": WEB_CLIENT_ID,
        "azp": ANDROID_CLIENT_ID,
        "sub": SUBJECT,
        "email": EMAIL,
        "email_verified": True,
        "nonce": NONCE,
        "iat": now,
        "exp": now + 3600,
    }
    claims.update(overrides)
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-kid"})


def make_verifier(monkeypatch) -> GoogleIdTokenVerifier:
    """A verifier whose key lookup returns the test key instead of Google's."""
    verifier = GoogleIdTokenVerifier(WEB_CLIENT_ID, [ANDROID_CLIENT_ID])
    monkeypatch.setattr(
        verifier._jwks_client,
        "get_signing_key_from_jwt",
        lambda token: SimpleNamespace(key=GOOGLE_KEY.public_key()),
    )
    return verifier
