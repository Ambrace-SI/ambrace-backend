"""The Cognito custom sign-in triggers, driven with events shaped like Cognito's."""

import json
import time

import pytest

from app.google_sign_in import triggers
from tests.google_tokens import (
    ANDROID_CLIENT_ID,
    SUBJECT,
    WEB_CLIENT_ID,
    google_token,
    make_verifier,
)

MOBILE_CLIENT = "mobile-client"
NATIVE_USERNAME = "3f1c0d1e-aaaa-bbbb-cccc-000000000001"


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("GOOGLE_OAUTH_WEB_CLIENT_ID", WEB_CLIENT_ID)
    monkeypatch.setenv("GOOGLE_ANDROID_CLIENT_IDS", ANDROID_CLIENT_ID)
    verifier = make_verifier(monkeypatch)
    monkeypatch.setattr(triggers, "_verifier", lambda: verifier)


def event(source, *, username=NATIVE_USERNAME, client=MOBILE_CLIENT, **request):
    return {
        "triggerSource": source,
        "userName": username,
        "callerContext": {"clientId": client},
        "request": {"userAttributes": {}, **request},
        "response": {},
    }


def linked(subject=SUBJECT, provider="Google", status="CONFIRMED"):
    return {
        "cognito:user_status": status,
        "identities": json.dumps([{"providerName": provider, "userId": subject}]),
    }


WEB_USER = {"cognito:user_status": "EXTERNAL_PROVIDER"}


def define(**request):
    return triggers.handler(
        event("DefineAuthChallenge_Authentication", **request), None
    )["response"]


def verify(answer, **kwargs):
    return triggers.handler(
        event(
            "VerifyAuthChallengeResponse_Authentication",
            challengeAnswer=answer,
            **kwargs,
        ),
        None,
    )["response"]["answerCorrect"]


# ------------------------------------------------------------------ define


def test_a_new_sign_in_gets_one_challenge():
    response = define(session=[])
    assert response == {
        "challengeName": "CUSTOM_CHALLENGE",
        "issueTokens": False,
        "failAuthentication": False,
    }


def test_a_correct_answer_issues_tokens():
    response = define(
        session=[{"challengeName": "CUSTOM_CHALLENGE", "challengeResult": True}]
    )
    assert response["issueTokens"] is True
    assert response["failAuthentication"] is False


@pytest.mark.parametrize(
    "session",
    [
        [{"challengeName": "CUSTOM_CHALLENGE", "challengeResult": False}],
        # A password step is not ours: never a reason to issue tokens.
        [{"challengeName": "SRP_A", "challengeResult": True}],
        [{"challengeName": "PASSWORD_VERIFIER", "challengeResult": True}],
        [
            {"challengeName": "CUSTOM_CHALLENGE", "challengeResult": False},
            {"challengeName": "CUSTOM_CHALLENGE", "challengeResult": True},
        ],
        [{"challengeName": "CUSTOM_CHALLENGE", "challengeResult": "true"}],
    ],
)
def test_anything_else_fails_the_sign_in(session):
    response = define(session=session)
    assert response["issueTokens"] is False
    assert response["failAuthentication"] is True


def test_an_unknown_user_looks_like_a_real_one():
    """Otherwise anyone could ask which emails have an account."""
    assert define(session=[], userNotFound=True) == define(session=[])


# ------------------------------------------------------------------ create


def test_the_challenge_carries_no_secret():
    response = triggers.handler(
        event("CreateAuthChallenge_Authentication", session=[]), None
    )["response"]
    assert response["privateChallengeParameters"] == {}
    assert response["publicChallengeParameters"] == {"answer": "google_id_token"}


# ------------------------------------------------------------------ verify


def test_a_user_with_this_google_account_linked_is_verified():
    assert verify(google_token(), userAttributes=linked()) is True


@pytest.mark.parametrize("username", [f"google_{SUBJECT}", f"Google_{SUBJECT}"])
def test_the_google_accounts_own_web_user_is_verified(username):
    assert verify(google_token(), username=username, userAttributes=WEB_USER) is True


def test_the_same_email_is_not_enough():
    attributes = {
        "cognito:user_status": "CONFIRMED",
        "email": "asha@gmail.com",
        "email_verified": "true",
    }
    assert verify(google_token(), userAttributes=attributes) is False


@pytest.mark.parametrize(
    "attributes",
    [
        linked(subject="999"),
        linked(provider="Facebook"),
        {"identities": "not json"},
        {"identities": json.dumps({"providerName": "Google", "userId": SUBJECT})},
        {"identities": json.dumps([{"providerName": "Google", "userId": 118}])},
        {"identities": json.dumps(["Google", SUBJECT])},
        {"identities": None},
        {},
    ],
)
def test_a_user_without_this_google_account_is_refused(attributes):
    attributes = {"cognito:user_status": "CONFIRMED", **attributes}
    assert verify(google_token(), userAttributes=attributes) is False


def test_another_google_accounts_web_user_is_refused():
    refused = verify(google_token(), username="google_999", userAttributes=WEB_USER)
    assert refused is False


@pytest.mark.parametrize(
    "status",
    ["UNCONFIRMED", "FORCE_CHANGE_PASSWORD", "RESET_REQUIRED", "ARCHIVED", "", None],
)
def test_only_a_user_in_normal_standing_is_signed_in(status):
    """Even with the right Google account linked, and whatever the API did."""
    assert verify(google_token(), userAttributes=linked(status=status)) is False
    web_user = {"cognito:user_status": status}
    assert (
        verify(google_token(), username=f"google_{SUBJECT}", userAttributes=web_user)
        is False
    )


def test_the_same_token_is_accepted_again_within_its_few_minutes():
    """Documented, not wished away: a token is short-lived, not single-use."""
    token = google_token()
    assert verify(token, userAttributes=linked()) is True
    assert verify(token, userAttributes=linked()) is True


def test_a_token_too_old_to_be_this_sign_in_is_refused():
    old = google_token(iat=int(time.time()) - 400)
    assert verify(old, userAttributes=linked()) is False


@pytest.mark.parametrize("answer", [None, "", "junk", google_token(azp="other")])
def test_a_bad_answer_is_refused(answer):
    assert verify(answer, userAttributes=linked()) is False


def test_an_unknown_user_is_refused():
    assert verify(google_token(), userAttributes=linked(), userNotFound=True) is False


def test_without_configuration_everything_is_refused(monkeypatch):
    monkeypatch.setattr(triggers, "_verifier", lambda: None)
    assert verify(google_token(), userAttributes=linked()) is False


def test_the_verifier_is_only_built_with_both_google_client_ids(monkeypatch):
    monkeypatch.undo()
    triggers._verifier.cache_clear()
    monkeypatch.setenv("GOOGLE_OAUTH_WEB_CLIENT_ID", WEB_CLIENT_ID)
    monkeypatch.setenv("GOOGLE_ANDROID_CLIENT_IDS", " , ")
    assert triggers._verifier() is None
    triggers._verifier.cache_clear()


def test_an_unexpected_trigger_raises():
    with pytest.raises(ValueError):
        triggers.handler(event("PreSignUp_SignUp"), None)


def test_nothing_personal_is_logged(caplog):
    with caplog.at_level("INFO"):
        verify(google_token(), userAttributes=linked())
        verify(google_token(), userAttributes={})
    assert "asha" not in caplog.text and SUBJECT not in caplog.text
