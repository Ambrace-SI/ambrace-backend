"""Reading linked Google accounts out of Cognito's `identities` attribute."""

import json

import pytest

from app.google_sign_in.identities import linked_google_subjects


def test_only_google_accounts_are_read():
    identities = json.dumps(
        [
            {"providerName": "Google", "userId": "42", "primary": "false"},
            {"providerName": "Google", "userId": "43"},
            {"providerName": "Facebook", "userId": "7"},
        ]
    )
    assert linked_google_subjects(identities) == {"42", "43"}


@pytest.mark.parametrize(
    "identities",
    [
        None,
        "",
        "not json",
        "{}",
        '{"providerName": "Google", "userId": "42"}',
        '["Google", "42"]',
        '[{"providerName": "Google"}]',
        '[{"providerName": "Google", "userId": 42}]',
        '[{"providerName": "google", "userId": "42"}]',
        [{"providerName": "Google", "userId": "42"}],
    ],
)
def test_anything_else_yields_nothing(identities):
    assert linked_google_subjects(identities) == frozenset()
