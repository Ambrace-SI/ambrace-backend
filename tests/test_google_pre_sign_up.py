"""The Cognito pre sign-up trigger, driven with events shaped like Cognito's."""

import json

import pytest
from botocore.exceptions import ClientError, ConnectTimeoutError

from app.google_sign_in import pre_sign_up

POOL = "ap-south-1_pool"
SUBJECT = "109876543210"
EMAIL = "student@gmail.com"
NATIVE_USERNAME = "3f1c0d1e-aaaa-bbbb-cccc-000000000001"


def cognito_error(code):
    return ClientError({"Error": {"Code": code}}, "Operation")


class FakeCognito:
    """Holds one email/password user and records the calls made."""

    def __init__(self, user=None, get_error=None, link_error=None):
        self.user = user
        self.get_error = get_error
        self.link_error = link_error
        self.calls = []

    def admin_get_user(self, **arguments):
        self.calls.append(("get", arguments))
        if self.get_error:
            raise self.get_error
        if self.user is None:
            raise cognito_error("UserNotFoundException")
        return self.user

    def admin_link_provider_for_user(self, **arguments):
        self.calls.append(("link", arguments))
        if self.link_error:
            raise self.link_error
        return {}

    @property
    def links(self):
        return [arguments for name, arguments in self.calls if name == "link"]


def password_user(status="CONFIRMED", enabled=True, verified="true", identities=None):
    attributes = [
        {"Name": "email", "Value": EMAIL},
        {"Name": "email_verified", "Value": verified},
    ]
    if identities is not None:
        attributes.append({"Name": "identities", "Value": json.dumps(identities)})
    return {
        "Username": NATIVE_USERNAME,
        "UserStatus": status,
        "Enabled": enabled,
        "UserAttributes": attributes,
    }


def event(
    source="PreSignUp_ExternalProvider",
    username=f"google_{SUBJECT}",
    email=EMAIL,
    verified="true",
):
    return {
        "triggerSource": source,
        "userPoolId": POOL,
        "userName": username,
        "request": {"userAttributes": {"email": email, "email_verified": verified}},
        "response": {},
    }


@pytest.fixture
def run(monkeypatch):
    def run(cognito, **kwargs):
        monkeypatch.setattr(pre_sign_up, "_cognito", lambda: cognito)
        sent = event(**kwargs)
        assert pre_sign_up.handler(sent, None) is sent
        return cognito

    return run


def test_links_google_to_the_password_user_with_the_same_gmail_address(run):
    cognito = run(FakeCognito(password_user()))

    assert cognito.calls[0] == ("get", {"UserPoolId": POOL, "Username": EMAIL})
    assert cognito.links == [
        {
            "UserPoolId": POOL,
            "DestinationUser": {
                "ProviderName": "Cognito",
                "ProviderAttributeValue": NATIVE_USERNAME,
            },
            "SourceUser": {
                "ProviderName": "Google",
                "ProviderAttributeName": "Cognito_Subject",
                "ProviderAttributeValue": SUBJECT,
            },
        }
    ]


def test_the_address_is_compared_in_lower_case(run):
    cognito = run(FakeCognito(password_user()), email=" Student@Gmail.com ")

    assert cognito.calls[0][1]["Username"] == EMAIL
    assert len(cognito.links) == 1


def test_the_provider_name_may_be_written_with_a_capital(run):
    assert (
        len(run(FakeCognito(password_user()), username=f"Google_{SUBJECT}").links) == 1
    )


def test_an_event_without_the_expected_parts_is_let_through(monkeypatch):
    cognito = FakeCognito(password_user())
    monkeypatch.setattr(pre_sign_up, "_cognito", lambda: cognito)
    for sent in (
        {"triggerSource": "PreSignUp_ExternalProvider"},
        {
            "triggerSource": "PreSignUp_ExternalProvider",
            "userName": f"google_{SUBJECT}",
        },
        {**event(), "userPoolId": None},
        {**event(), "request": {"userAttributes": None}},
    ):
        assert pre_sign_up.handler(sent, None) is sent
    assert cognito.calls == []


def test_a_user_found_under_another_address_is_not_linked(run):
    user = password_user()
    user["UserAttributes"][0]["Value"] = "someone.else@gmail.com"

    assert run(FakeCognito(user)).links == []


def test_the_two_calls_fit_inside_cognitos_five_seconds(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    pre_sign_up._cognito.cache_clear()
    config = pre_sign_up._cognito().meta.config
    pre_sign_up._cognito.cache_clear()

    assert 2 * (config.connect_timeout + config.read_timeout) <= 4
    assert config.retries["total_max_attempts"] == 1


def test_a_new_google_person_is_let_through_untouched(run):
    assert run(FakeCognito(user=None)).links == []


@pytest.mark.parametrize(
    "source", ["PreSignUp_SignUp", "PreSignUp_AdminCreateUser", "Something_Else"]
)
def test_other_sign_ups_never_reach_cognito(run, source):
    assert run(FakeCognito(password_user()), source=source).calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"verified": "false"},
        {"verified": ""},
        # Google checked these once; it does not run the mailbox.
        {"email": "student@yahoo.com"},
        {"email": "student@school.example"},
        {"email": "student@gmail.com.evil.example"},
        {"email": ""},
        # Another provider, or a name that is not a provider's at all.
        {"username": f"facebook_{SUBJECT}"},
        {"username": "google_"},
        {"username": "google_12_34"},
        {"username": NATIVE_USERNAME},
    ],
)
def test_an_address_google_cannot_vouch_for_is_never_looked_up(run, kwargs):
    assert run(FakeCognito(password_user()), **kwargs).calls == []


@pytest.mark.parametrize(
    "user",
    [
        password_user(status="UNCONFIRMED"),
        password_user(status="FORCE_CHANGE_PASSWORD"),
        password_user(status="RESET_REQUIRED"),
        password_user(status="EXTERNAL_PROVIDER"),
        password_user(enabled=False),
        password_user(verified="false"),
        password_user(
            identities=[{"providerName": "Google", "userId": "someone-else"}]
        ),
    ],
)
def test_an_account_that_is_not_in_normal_standing_is_not_linked(run, user):
    assert run(FakeCognito(user)).links == []


def test_a_refused_link_lets_the_sign_up_go_ahead(run):
    cognito = run(
        FakeCognito(
            password_user(), link_error=cognito_error("InvalidParameterException")
        )
    )

    assert len(cognito.links) == 1


@pytest.mark.parametrize(
    "busy",
    [
        {"get_error": cognito_error("TooManyRequestsException")},
        {"link_error": cognito_error("InternalErrorException")},
        # A permissions fault must show, not hide as duplicate accounts.
        {"get_error": cognito_error("AccessDeniedException")},
        {"link_error": cognito_error("ResourceNotFoundException")},
        {"get_error": ConnectTimeoutError(endpoint_url="https://cognito")},
    ],
)
def test_when_cognito_cannot_be_asked_the_attempt_is_refused(monkeypatch, busy):
    monkeypatch.setattr(
        pre_sign_up, "_cognito", lambda: FakeCognito(password_user(), **busy)
    )

    with pytest.raises(pre_sign_up.TryAgain):
        pre_sign_up.handler(event(), None)


def test_no_address_or_account_id_is_logged(run, caplog):
    with caplog.at_level("INFO"):
        run(FakeCognito(password_user()))

    assert "outcome=linked" in caplog.text
    assert EMAIL not in caplog.text and SUBJECT not in caplog.text
