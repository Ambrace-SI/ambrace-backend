# Ambrace Prod account. No secrets belong in this file.
environment           = "prod"
aws_account_id        = "074259854866"
log_retention_in_days = 30
custom_domain_name    = "api.ambrace.in"
cors_allowed_origins = [
  "https://app.ambrace.in",
]
web_app_url = "https://app.ambrace.in"

# Sign-in. The prefix is registered in the Google OAuth client "Ambrace Prod".
cognito_domain_prefix = "ambrace"
auth_callback_urls = [
  "https://app.ambrace.in/auth/callback",
]
# Where the web app asks to return after sign-out: its sign-in page. Cognito
# compares the whole address, so the bare site address is refused.
auth_logout_urls = [
  "https://app.ambrace.in/sign-in",
]

# Google sign-in in the Android app (Android's own account sheet). List the Google Cloud
# OAuth client ids of type Android for in.ambrace.app, one per signing key.
# Public identifiers. Empty = off.
#
# Play re-signs the store app, so these are for the three app signing key
# fingerprints Play Console lists (classical, post-quantum, previous), not the
# EAS upload key. Play doesn't label them, so each has its own client (AMBRACE-100).
google_android_client_ids = [
  "652030700316-1ok2hhl5lloo48jh2a9d291d9vmvua1u.apps.googleusercontent.com", # Play app signing key 1
  "652030700316-nsd0tk0vtlmcuc2t07pjrun7pgjnd7mb.apps.googleusercontent.com", # Play app signing key 2
  "652030700316-jtqm4qu477j1u8s1smsvj9272bjhen8a.apps.googleusercontent.com", # Play app signing key 3
]

# Student memory (AMBRACE-126). To back it out, set this to false; never clear the table name.
learner_memory_enabled = true
