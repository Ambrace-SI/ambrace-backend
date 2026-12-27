# Ambrace Dev account. No secrets belong in this file.
environment           = "dev"
aws_account_id        = "798299234172"
log_retention_in_days = 14
custom_domain_name    = "api-dev.ambrace.in"
cors_allowed_origins = [
  "https://app-dev.ambrace.in",
  "http://localhost:3000",
]
web_app_url = "https://app-dev.ambrace.in"

# Sign-in. The prefix is registered in the Google OAuth client "Ambrace Dev".
cognito_domain_prefix = "ambrace-dev"
auth_callback_urls = [
  "https://app-dev.ambrace.in/auth/callback",
  "http://localhost:3000/auth/callback",
]
# Where the web app asks to return after sign-out: its sign-in page. Cognito
# compares the whole address, so the bare site address is refused.
auth_logout_urls = [
  "https://app-dev.ambrace.in/sign-in",
  "http://localhost:3000/sign-in",
]

# Google sign-in in the Android app (Android's own account sheet). List the Google Cloud
# OAuth client ids of type Android for in.ambrace.app.dev, one per signing key.
# Public identifiers. Empty = off.
google_android_client_ids = [
  "652030700316-12kscn37l79at311mbesck2kat0bknge.apps.googleusercontent.com", # local builds (debug key)
  "652030700316-uaarqu7e6mkdnbra35ejrvp9d4hdj3ro.apps.googleusercontent.com", # EAS cloud builds (AMBRACE-121)
]

# Student memory (AMBRACE-126). On in dev for testing; prod stays off until both
# pre-prod gates in docs/student-memory-design.md pass.
learner_memory_enabled = true

# Background reports (AMBRACE-126). Dev stays on Haiku while the worker flow is
# tested; remove this line to take the default (rollout step 4 of
# docs/background-reports-plan.md).
evaluation_model = "anthropic:claude-haiku-5-5"
