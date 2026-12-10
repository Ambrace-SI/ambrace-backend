"""Which Google accounts are linked to a Cognito user.

Cognito records linked sign-in providers in the user's `identities`
attribute, a JSON list. The API (when it prepares a user) and the sign-in
triggers (when they decide whether to issue tokens) must read it the same
way, so both use this.
"""

import json

# The name of the Google provider on the user pool (infra/app/cognito.tf). A
# person who first signed in with Google on the web is the user
# "Google_<google account id>".
GOOGLE_PROVIDER = "Google"


def linked_google_subjects(identities: object) -> frozenset[str]:
    """The Google account ids in an `identities` attribute value.

    Anything that is not the JSON list Cognito writes yields nothing.
    """
    if not isinstance(identities, str) or not identities:
        return frozenset()
    try:
        entries = json.loads(identities)
    except ValueError:
        return frozenset()
    if not isinstance(entries, list):
        return frozenset()
    return frozenset(
        entry["userId"]
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("providerName") == GOOGLE_PROVIDER
        and isinstance(entry.get("userId"), str)
    )
