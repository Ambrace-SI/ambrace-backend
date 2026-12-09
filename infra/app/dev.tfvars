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

# The mobile app ("Ambrace Dev", scheme ambrace-dev://) has its own app client. Cognito
# sends the user back to the app itself after Google sign-in and sign-out.
mobile_callback_urls = ["ambrace-dev://"]
mobile_logout_urls   = ["ambrace-dev://"]
