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

# The mobile app ("Ambrace", scheme ambrace://) has its own app client. Cognito
# sends the user back to the app itself after Google sign-in and sign-out.
mobile_callback_urls = ["ambrace://"]
mobile_logout_urls   = ["ambrace://"]
