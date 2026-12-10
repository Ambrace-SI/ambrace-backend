"""Native Google sign-in for the Android app (AMBRACE-119).

The phone gets a Google ID token from Android's own account sheet. This
package checks that token (`id_token`) and holds the Cognito custom sign-in
triggers that turn it into our own tokens (`triggers`).

It imports nothing else from the application: the triggers run in their own
small Lambda, which has no access to the API's settings or secrets.
"""
