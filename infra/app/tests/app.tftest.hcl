# Offline contract tests for the application stack. No AWS credentials needed.
# Requires the Lambda artifact to exist: python scripts/build_lambda.py

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::798299234172:role/mock-runtime"
    }
  }
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "798299234172"
    }
  }
  mock_data "aws_region" {
    defaults = {
      name = "ap-south-1"
    }
  }
  mock_data "aws_ssm_parameter" {
    defaults = {
      type  = "SecureString"
      value = "{\"client_id\":\"mock-client-id.apps.googleusercontent.com\",\"client_secret\":\"mock-secret\"}"
    }
  }
  mock_data "aws_acm_certificate" {
    defaults = {
      arn = "arn:aws:acm:ap-south-1:798299234172:certificate/00000000-0000-0000-0000-000000000000"
    }
  }
}

variables {
  environment          = "dev"
  aws_account_id       = "798299234172"
  cors_allowed_origins = ["https://app-dev.ambrace.in", "http://localhost:3000"]
  custom_domain_name   = "api-dev.ambrace.in"
  web_app_url          = "https://app-dev.ambrace.in"

  cognito_domain_prefix = "ambrace-dev"
  auth_callback_urls    = ["https://app-dev.ambrace.in/auth/callback", "http://localhost:3000/auth/callback"]
  auth_logout_urls      = ["https://app-dev.ambrace.in/sign-in", "http://localhost:3000/sign-in"]
}

run "dev_sessions" {
  command = plan

  assert {
    condition     = aws_dynamodb_table.sessions.name == "ambrace-dev-sessions"
    error_message = "DEV must use its own table."
  }
  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.DYNAMODB_TABLE_NAME == "ambrace-dev-sessions"
    error_message = "DEV Lambda must receive the DEV table name."
  }
  assert {
    condition     = aws_dynamodb_table.sessions.hash_key == "pk" && aws_dynamodb_table.sessions.range_key == "sk"
    error_message = "Session table must use composite owner/session keys."
  }
  assert {
    condition     = aws_dynamodb_table.sessions.billing_mode == "PROVISIONED" && aws_dynamodb_table.sessions.read_capacity == 15 && aws_dynamodb_table.sessions.write_capacity == 5
    error_message = "Sessions capacity must retain the deliberate 15 read, 5 write allocation."
  }
  assert {
    condition     = length(aws_dynamodb_table.sessions.global_secondary_index) == 0 && length(aws_dynamodb_table.sessions.local_secondary_index) == 0
    error_message = "Current access patterns need no indexes."
  }
}

run "prod_sessions" {
  command = plan

  variables {
    environment          = "prod"
    aws_account_id       = "074259854866"
    cors_allowed_origins = ["https://app.ambrace.in"]
    web_app_url          = "https://app.ambrace.in"
    custom_domain_name   = "api.ambrace.in"
  }

  assert {
    condition     = aws_dynamodb_table.sessions.name == "ambrace-prod-sessions"
    error_message = "PROD must use its own table."
  }
  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.DYNAMODB_TABLE_NAME == "ambrace-prod-sessions"
    error_message = "PROD Lambda must receive the PROD table name."
  }
  assert {
    condition     = aws_dynamodb_table.sessions.deletion_protection_enabled
    error_message = "PROD table must have deletion protection."
  }
}

run "dev_memory" {
  command = plan

  assert {
    condition     = aws_dynamodb_table.memory.name == "ambrace-dev-memory"
    error_message = "DEV must use its own memory table."
  }
  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.MEMORY_TABLE_NAME == "ambrace-dev-memory"
    error_message = "DEV Lambda must receive the DEV memory table name."
  }
  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.LEARNER_MEMORY_ENABLED == "false"
    error_message = "Learner memory must stay off unless it is switched on."
  }
  assert {
    condition     = aws_dynamodb_table.memory.hash_key == "pk" && aws_dynamodb_table.memory.range_key == "sk"
    error_message = "Memory table must use composite owner/chapter keys."
  }
  assert {
    condition     = aws_dynamodb_table.memory.billing_mode == "PROVISIONED" && aws_dynamodb_table.memory.read_capacity == 5 && aws_dynamodb_table.memory.write_capacity == 5
    error_message = "Memory table capacity must retain the deliberate 5/5 allocation."
  }
  assert {
    condition     = length(aws_dynamodb_table.memory.global_secondary_index) == 0 && length(aws_dynamodb_table.memory.local_secondary_index) == 0
    error_message = "Current access patterns need no indexes."
  }
  assert {
    condition     = !aws_dynamodb_table.memory.deletion_protection_enabled
    error_message = "Only PROD protects its tables from deletion."
  }
}

run "prod_memory" {
  command = plan

  variables {
    environment          = "prod"
    aws_account_id       = "074259854866"
    cors_allowed_origins = ["https://app.ambrace.in"]
    web_app_url          = "https://app.ambrace.in"
    custom_domain_name   = "api.ambrace.in"
  }

  assert {
    condition     = aws_dynamodb_table.memory.name == "ambrace-prod-memory"
    error_message = "PROD must use its own memory table."
  }
  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.MEMORY_TABLE_NAME == "ambrace-prod-memory"
    error_message = "PROD Lambda must receive the PROD memory table name."
  }
  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.LEARNER_MEMORY_ENABLED == "false"
    error_message = "Learner memory must stay off unless it is switched on."
  }
  assert {
    condition     = aws_dynamodb_table.memory.hash_key == "pk" && aws_dynamodb_table.memory.range_key == "sk"
    error_message = "Memory table must use composite owner/chapter keys."
  }
  assert {
    condition     = aws_dynamodb_table.memory.billing_mode == "PROVISIONED" && aws_dynamodb_table.memory.read_capacity == 5 && aws_dynamodb_table.memory.write_capacity == 5
    error_message = "Memory table capacity must retain the deliberate 5/5 allocation."
  }
  assert {
    condition     = length(aws_dynamodb_table.memory.global_secondary_index) == 0 && length(aws_dynamodb_table.memory.local_secondary_index) == 0
    error_message = "Current access patterns need no indexes."
  }
  assert {
    condition     = aws_dynamodb_table.memory.deletion_protection_enabled
    error_message = "PROD memory table must have deletion protection."
  }
}

run "bootstrap_contract" {
  command = plan

  assert {
    condition     = aws_iam_role.lambda_runtime.permissions_boundary == "arn:aws:iam::798299234172:policy/ambrace-dev-runtime-boundary"
    error_message = "Runtime roles must carry the bootstrap boundary or the deploy role cannot create them."
  }
  assert {
    condition     = startswith(aws_iam_role.lambda_runtime.name, "ambrace-dev-")
    error_message = "Roles must be named ambrace-<env>-* to be within reach of the deploy role."
  }
  assert {
    condition     = aws_ssm_parameter.google_api_key.name == "/ambrace/dev/google_api_key"
    error_message = "Parameters must live under /ambrace/<env>/."
  }
  assert {
    condition     = aws_ssm_parameter.anthropic_api_key.name == "/ambrace/dev/anthropic_api_key" && aws_ssm_parameter.anthropic_api_key.type == "SecureString"
    error_message = "The Anthropic key must be a SecureString under /ambrace/<env>/."
  }
  assert {
    condition     = aws_cloudwatch_log_group.lambda.name == "/aws/lambda/ambrace-dev-backend"
    error_message = "Log group must match the log scope of the deploy role."
  }
}

run "runtime_platform" {
  command = plan

  assert {
    condition     = aws_lambda_function.backend.runtime == "python3.13" && aws_lambda_function.backend.architectures[0] == "arm64"
    error_message = "The artifact is built for Python 3.13 on arm64."
  }
  assert {
    condition     = strcontains(aws_lambda_function.backend.layers[0], "LambdaAdapterLayerArm64")
    error_message = "The Web Adapter layer must match the function architecture."
  }
}

run "browser_origins_are_exact" {
  command = plan

  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.CORS_ORIGINS == "https://app-dev.ambrace.in,http://localhost:3000"
    error_message = "The app must receive exactly the configured origins."
  }
}

run "the_web_build_reads_its_settings_from_ssm" {
  command = plan

  assert {
    condition     = output.web_settings_path == "/ambrace/dev/web"
    error_message = "Web settings path is a contract with the web deploy role's read permission."
  }

  assert {
    condition = toset(keys(aws_ssm_parameter.web_setting)) == toset([
      "app_url", "api_base_url", "cognito_user_pool_id", "cognito_client_id", "cognito_domain",
    ])
    error_message = "The web build needs exactly these settings."
  }

  assert {
    condition     = aws_ssm_parameter.web_setting["app_url"].value == "https://app-dev.ambrace.in"
    error_message = "The web app must be told its own address."
  }

  assert {
    condition     = aws_ssm_parameter.web_setting["api_base_url"].value == "https://api-dev.ambrace.in"
    error_message = "With a custom domain, the web app calls the API on it."
  }

  assert {
    condition     = alltrue([for parameter in aws_ssm_parameter.web_setting : parameter.type == "String" && parameter.tier == "Standard"])
    error_message = "Web settings are public values: plain String, free Standard tier."
  }
}

run "analytics_settings_exist_but_are_filled_in_by_hand" {
  command = plan

  assert {
    condition     = aws_ssm_parameter.web_analytics_setting["posthog_key"].name == "/ambrace/dev/web/posthog_key"
    error_message = "The web pipeline reads the key from this exact name."
  }

  assert {
    condition     = aws_ssm_parameter.web_analytics_setting["posthog_host"].name == "/ambrace/dev/web/posthog_host"
    error_message = "The web pipeline reads the host from this exact name."
  }

  assert {
    condition     = !startswith(aws_ssm_parameter.web_analytics_setting["posthog_key"].value, "phc_")
    error_message = "A new environment starts with analytics off: the web app only accepts a value starting with phc_ as a key."
  }

  assert {
    condition     = startswith(aws_ssm_parameter.web_analytics_setting["posthog_host"].value, "https://")
    error_message = "Events are only ever sent over HTTPS."
  }

  assert {
    condition     = alltrue([for parameter in aws_ssm_parameter.web_analytics_setting : parameter.type == "String" && parameter.tier == "Standard"])
    error_message = "A PostHog project key is public: plain String, free Standard tier."
  }
}

run "rejects_a_web_app_the_api_would_refuse" {
  command = plan

  variables {
    web_app_url = "https://somewhere-else.ambrace.in"
  }

  expect_failures = [var.web_app_url]
}

run "rejects_wildcard_origin" {
  command = plan

  variables {
    cors_allowed_origins = ["https://*.vercel.app"]
  }

  expect_failures = [var.cors_allowed_origins]
}

run "sign_in_is_free_tier_and_protected" {
  command = plan

  assert {
    condition     = aws_cognito_user_pool.main.user_pool_tier == "LITE"
    error_message = "The user pool must stay on the cheapest feature plan."
  }

  assert {
    condition     = aws_cognito_user_pool.main.deletion_protection == "ACTIVE"
    error_message = "Deleting the user pool deletes every account; protection must stay on."
  }

  assert {
    condition     = aws_cognito_user_pool.main.mfa_configuration == "OFF"
    error_message = "MFA by text message costs money and is not part of the MVP."
  }

  assert {
    condition     = aws_cognito_user_pool.main.email_configuration[0].email_sending_account == "COGNITO_DEFAULT"
    error_message = "Email must use the built-in Cognito sender, not SES."
  }

  assert {
    condition     = toset(aws_cognito_user_pool.main.username_attributes) == toset(["email"])
    error_message = "People sign in with their email address."
  }
}

run "web_client_is_public_pkce_client" {
  command = plan

  assert {
    condition     = aws_cognito_user_pool_client.web.generate_secret == false
    error_message = "A browser app cannot keep a client secret."
  }

  assert {
    condition     = toset(aws_cognito_user_pool_client.web.allowed_oauth_flows) == toset(["code"])
    error_message = "Only the authorization-code flow is allowed (no implicit flow)."
  }

  assert {
    condition     = toset(aws_cognito_user_pool_client.web.supported_identity_providers) == toset(["COGNITO", "Google"])
    error_message = "Sign-in must offer email/password and Google."
  }

  assert {
    condition     = !contains(aws_cognito_user_pool_client.web.explicit_auth_flows, "ALLOW_USER_PASSWORD_AUTH")
    error_message = "Plain password sign-in must stay disabled; the app uses SRP."
  }

  assert {
    condition     = toset(aws_cognito_user_pool_client.web.callback_urls) == toset(["https://app-dev.ambrace.in/auth/callback", "http://localhost:3000/auth/callback"])
    error_message = "Cognito must only return users to the configured URLs."
  }
}

# The value itself is only read during apply on a first deployment, so its
# format check (secrets.tf) cannot be exercised by these plan-only tests.
run "google_sign_in_is_wired_to_the_ssm_parameter" {
  command = plan

  assert {
    condition     = aws_ssm_parameter.google_oauth.name == "/ambrace/dev/google_oauth" && aws_ssm_parameter.google_oauth.type == "SecureString"
    error_message = "Google credentials live in one encrypted SSM parameter per environment."
  }

  assert {
    condition     = data.aws_ssm_parameter.google_oauth.name == aws_ssm_parameter.google_oauth.name
    error_message = "Terraform must read the same parameter it creates."
  }

  assert {
    condition     = aws_cognito_identity_provider.google.provider_type == "Google"
    error_message = "The identity provider must be Google."
  }

  assert {
    condition     = aws_cognito_user_pool_domain.main.domain == "ambrace-dev"
    error_message = "The sign-in address must match the one registered with Google."
  }
}

run "rejects_reserved_word_in_domain_prefix" {
  command = plan

  variables {
    cognito_domain_prefix = "ambrace-cognito"
  }

  expect_failures = [var.cognito_domain_prefix]
}

run "rejects_wildcard_callback" {
  command = plan

  variables {
    auth_callback_urls = ["https://*.ambrace.in/auth/callback"]
  }

  expect_failures = [var.auth_callback_urls]
}

# The web app asks Cognito to return to /sign-in after sign-out. Cognito
# compares the whole address, so the bare site address breaks sign-out for
# every Google account ("Required parameters missing").
run "rejects_a_sign_out_address_the_web_app_never_asks_for" {
  command = plan

  variables {
    auth_logout_urls = ["https://app-dev.ambrace.in"]
  }

  expect_failures = [var.auth_logout_urls]
}

run "sign_out_returns_to_the_sign_in_page" {
  command = plan

  assert {
    condition     = aws_cognito_user_pool_client.web.logout_urls == toset(["https://app-dev.ambrace.in/sign-in", "http://localhost:3000/sign-in"])
    error_message = "The web client must allow sign-out to return to the sign-in page."
  }
}

run "mobile_client_has_no_browser_sign_in" {
  command = plan

  assert {
    condition     = aws_cognito_user_pool_client.mobile.generate_secret == false
    error_message = "An app cannot keep a client secret."
  }
  assert {
    condition     = aws_cognito_user_pool_client.mobile.allowed_oauth_flows_user_pool_client == false && length(aws_cognito_user_pool_client.mobile.allowed_oauth_flows) == 0 && length(aws_cognito_user_pool_client.mobile.callback_urls) == 0 && length(aws_cognito_user_pool_client.mobile.logout_urls) == 0
    error_message = "The mobile client has no hosted pages and no redirect addresses: the app never opens a browser."
  }
  assert {
    condition = (
      aws_cognito_user_pool_client.mobile.access_token_validity == aws_cognito_user_pool_client.web.access_token_validity &&
      aws_cognito_user_pool_client.mobile.id_token_validity == aws_cognito_user_pool_client.web.id_token_validity &&
      aws_cognito_user_pool_client.mobile.refresh_token_validity == aws_cognito_user_pool_client.web.refresh_token_validity &&
      aws_cognito_user_pool_client.mobile.enable_token_revocation == true &&
      aws_cognito_user_pool_client.mobile.prevent_user_existence_errors == "ENABLED"
    )
    error_message = "The mobile client must keep the web client's token lifetimes, revocation and user-existence protection."
  }
  assert {
    condition     = toset(aws_cognito_user_pool_client.web.callback_urls) == toset(["https://app-dev.ambrace.in/auth/callback", "http://localhost:3000/auth/callback"])
    error_message = "The web client must keep its own https-only addresses."
  }
}


run "api_accepts_tokens_from_both_app_clients" {
  command = plan

  override_resource {
    target          = aws_cognito_user_pool_client.web
    values          = { id = "webclientid" }
    override_during = plan
  }
  override_resource {
    target          = aws_cognito_user_pool_client.mobile
    values          = { id = "mobileclientid" }
    override_during = plan
  }

  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.COGNITO_APP_CLIENT_ID == "webclientid"
    error_message = "The web client's setting keeps its name and value."
  }
  assert {
    condition     = aws_lambda_function.backend.environment[0].variables.COGNITO_MOBILE_APP_CLIENT_ID == "mobileclientid"
    error_message = "The API must accept the mobile app's client as well."
  }
}

# ------------------------------------------------------------------------------
# Native Google sign-in for the Android app (AMBRACE-119)
# ------------------------------------------------------------------------------

run "native_google_sign_in_is_off_until_android_clients_are_listed" {
  command = plan

  assert {
    condition     = length(aws_lambda_function.google_sign_in) == 0 && length(aws_iam_role.google_sign_in) == 0 && length(aws_iam_role_policy.lambda_cognito_google_sign_in) == 0
    error_message = "Without Android client ids nothing for native Google sign-in may be created."
  }
  assert {
    condition = (
      aws_cognito_user_pool.main.lambda_config[0].define_auth_challenge == null &&
      aws_cognito_user_pool.main.lambda_config[0].create_auth_challenge == null &&
      aws_cognito_user_pool.main.lambda_config[0].verify_auth_challenge_response == null
    )
    error_message = "Without Android client ids the user pool must have no custom sign-in triggers."
  }
  assert {
    condition     = length(aws_apigatewayv2_route.google_sign_in) == 0 && length(aws_apigatewayv2_stage.default.route_settings) == 0
    error_message = "Without Android client ids the sign-in route and its throttle must not exist."
  }
  assert {
    condition     = toset(aws_cognito_user_pool_client.mobile.explicit_auth_flows) == toset(["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"])
    error_message = "Without Android client ids the mobile client must not allow the custom flow."
  }
  assert {
    condition     = !contains(keys(aws_lambda_function.backend.environment[0].variables), "GOOGLE_ANDROID_CLIENT_IDS")
    error_message = "Without Android client ids the API must leave native Google sign-in switched off."
  }
}

run "native_google_sign_in_is_wired_for_the_mobile_client_only" {
  command = plan

  variables {
    google_android_client_ids = ["111-debug.apps.googleusercontent.com", "111-release.apps.googleusercontent.com"]
  }

  assert {
    condition     = contains(aws_cognito_user_pool_client.mobile.explicit_auth_flows, "ALLOW_CUSTOM_AUTH")
    error_message = "The mobile client must allow the custom flow once native Google sign-in is configured."
  }
  assert {
    condition     = toset(aws_cognito_user_pool_client.web.explicit_auth_flows) == toset(["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"])
    error_message = "The web client must never allow the custom flow: the triggers trust that only the app reaches them."
  }
  assert {
    condition     = !contains(aws_cognito_user_pool_client.mobile.explicit_auth_flows, "ALLOW_USER_PASSWORD_AUTH") && !contains(aws_cognito_user_pool_client.mobile.explicit_auth_flows, "ALLOW_ADMIN_USER_PASSWORD_AUTH")
    error_message = "The mobile client must never send a password in the clear."
  }
  assert {
    condition = (
      aws_lambda_function.google_sign_in[0].function_name == "ambrace-dev-google-sign-in" &&
      aws_lambda_function.google_sign_in[0].handler == "app.google_sign_in.triggers.handler" &&
      aws_lambda_function.google_sign_in[0].runtime == "python3.13" &&
      aws_lambda_function.google_sign_in[0].architectures == tolist(["arm64"]) &&
      aws_lambda_function.google_sign_in[0].timeout <= 5 &&
      aws_lambda_function.google_sign_in[0].layers == null
    )
    error_message = "The triggers run as a plain arm64 Python handler that answers within Cognito's five seconds."
  }
  assert {
    condition = (
      contains(keys(aws_lambda_function.google_sign_in[0].environment[0].variables), "GOOGLE_OAUTH_WEB_CLIENT_ID") &&
      aws_lambda_function.google_sign_in[0].environment[0].variables.GOOGLE_ANDROID_CLIENT_IDS == "111-debug.apps.googleusercontent.com,111-release.apps.googleusercontent.com" &&
      length(aws_lambda_function.google_sign_in[0].environment[0].variables) == 2
    )
    error_message = "The triggers get the Google web client the user pool uses, the Android clients, and nothing else (no secrets, no table)."
  }
  assert {
    condition = (
      contains(keys(aws_lambda_function.backend.environment[0].variables), "GOOGLE_OAUTH_WEB_CLIENT_ID") &&
      aws_lambda_function.backend.environment[0].variables.GOOGLE_ANDROID_CLIENT_IDS == "111-debug.apps.googleusercontent.com,111-release.apps.googleusercontent.com"
    )
    error_message = "The API must check Google tokens against the same clients as the triggers."
  }
  assert {
    condition     = aws_iam_role.google_sign_in[0].permissions_boundary == "arn:aws:iam::798299234172:policy/ambrace-dev-runtime-boundary"
    error_message = "The trigger role must carry the runtime boundary."
  }
  assert {
    condition     = aws_cloudwatch_log_group.google_sign_in[0].name == "/aws/lambda/ambrace-dev-google-sign-in" && aws_cloudwatch_log_group.google_sign_in[0].retention_in_days == 14
    error_message = "The trigger log group must be managed here, with retention."
  }
  assert {
    condition     = aws_lambda_permission.google_sign_in_cognito[0].principal == "cognito-idp.amazonaws.com" && aws_lambda_permission.google_sign_in_cognito[0].action == "lambda:InvokeFunction"
    error_message = "Only Cognito may invoke the triggers."
  }
  assert {
    condition     = aws_cognito_user_pool.main.user_pool_tier == "LITE"
    error_message = "Custom sign-in triggers are part of the Lite plan; the plan must not change."
  }
  assert {
    condition = (
      aws_apigatewayv2_route.google_sign_in[0].route_key == "POST /api/v1/auth/google" &&
      one(aws_apigatewayv2_stage.default.route_settings).route_key == "POST /api/v1/auth/google" &&
      one(aws_apigatewayv2_stage.default.route_settings).throttling_rate_limit < var.api_throttling_rate_limit &&
      one(aws_apigatewayv2_stage.default.route_settings).throttling_burst_limit < var.api_throttling_burst_limit
    )
    error_message = "The public sign-in route needs its own, lower throttle inside the API-wide one."
  }
  assert {
    condition = (
      toset(data.aws_iam_policy_document.lambda_cognito_google_sign_in.statement[0].actions) ==
      toset(["cognito-idp:AdminGetUser", "cognito-idp:AdminCreateUser", "cognito-idp:AdminSetUserPassword", "cognito-idp:AdminLinkProviderForUser"])
    )
    error_message = "Sign-in may read, create and link single users: never search the pool or delete a user."
  }
}

run "rejects_an_android_client_id_that_is_not_one" {
  command = plan

  variables {
    google_android_client_ids = ["in.ambrace.app.dev"]
  }

  expect_failures = [var.google_android_client_ids]
}

run "rejects_an_android_client_id_listed_twice" {
  command = plan

  variables {
    google_android_client_ids = ["111-debug.apps.googleusercontent.com", "111-debug.apps.googleusercontent.com"]
  }

  expect_failures = [var.google_android_client_ids]
}

# ------------------------------------------------------------------------------
# One account per person on the web (AMBRACE-118)
# ------------------------------------------------------------------------------

run "a_first_google_sign_in_on_the_web_can_be_linked" {
  command = plan

  assert {
    condition = (
      aws_lambda_function.google_web_link.function_name == "ambrace-dev-google-web-link" &&
      aws_lambda_function.google_web_link.handler == "app.google_sign_in.pre_sign_up.handler" &&
      aws_lambda_function.google_web_link.runtime == "python3.13" &&
      aws_lambda_function.google_web_link.architectures == tolist(["arm64"]) &&
      aws_lambda_function.google_web_link.timeout <= 5 &&
      aws_lambda_function.google_web_link.layers == null &&
      length(aws_lambda_function.google_web_link.environment) == 0
    )
    error_message = "The pre sign-up trigger runs as a plain arm64 Python handler with no settings, within Cognito's five seconds."
  }
  assert {
    condition     = length(aws_cognito_user_pool.main.lambda_config) == 1
    error_message = "The user pool must call the pre sign-up trigger in every environment, with or without native Google sign-in."
  }
  assert {
    condition = toset(data.aws_iam_policy_document.google_web_link_cognito.statement[0].actions) == toset([
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminLinkProviderForUser",
    ])
    error_message = "The trigger may read one user and link Google to it, and nothing else: no search, create, change or delete."
  }
  assert {
    condition     = aws_iam_role.google_web_link.permissions_boundary == "arn:aws:iam::798299234172:policy/ambrace-dev-runtime-boundary"
    error_message = "The trigger role must carry the runtime boundary."
  }
  assert {
    condition     = aws_cloudwatch_log_group.google_web_link.name == "/aws/lambda/ambrace-dev-google-web-link" && aws_cloudwatch_log_group.google_web_link.retention_in_days == 14
    error_message = "The trigger log group must be managed here, with retention."
  }
  assert {
    condition = (
      aws_lambda_permission.google_web_link_cognito.principal == "cognito-idp.amazonaws.com" &&
      aws_lambda_permission.google_web_link_cognito.action == "lambda:InvokeFunction" &&
      aws_lambda_permission.google_web_link_cognito.source_account == "798299234172" &&
      aws_lambda_permission.google_web_link_cognito.source_arn == "arn:aws:cognito-idp:ap-south-1:798299234172:userpool/*"
    )
    error_message = "Only Cognito, for a user pool of this account, may invoke the trigger."
  }
}

run "report_worker_is_wired" {
  command = plan

  assert {
    condition = (
      aws_lambda_function.report_worker.function_name == "ambrace-dev-report-worker" &&
      aws_lambda_function.report_worker.handler == "app.report_worker.handler" &&
      aws_lambda_function.report_worker.runtime == "python3.13" &&
      aws_lambda_function.report_worker.architectures == tolist(["arm64"]) &&
      aws_lambda_function.report_worker.timeout == 120 &&
      aws_lambda_function.report_worker.layers == null
    )
    error_message = "The report worker is a plain Python handler on the API's artifact: 120 seconds, no web adapter layer."
  }
  assert {
    condition = (
      aws_lambda_function.report_worker.environment[0].variables.DYNAMODB_TABLE_NAME == "ambrace-dev-sessions" &&
      length([
        for key in keys(aws_lambda_function.report_worker.environment[0].variables) : key
        if key == "AWS_LAMBDA_EXEC_WRAPPER" || key == "PORT" || startswith(key, "AWS_LWA_")
      ]) == 0
    )
    error_message = "The worker gets the application settings and none of the Lambda Web Adapter ones."
  }
  assert {
    condition = (
      aws_lambda_function.backend.environment[0].variables.REPORT_WORKER_FUNCTION == aws_lambda_function.report_worker.function_name &&
      aws_lambda_function.backend.environment[0].variables.AWS_LAMBDA_EXEC_WRAPPER == "/opt/bootstrap"
    )
    error_message = "The API must start the worker by its name, and keep its web adapter settings."
  }
  assert {
    condition     = aws_cloudwatch_log_group.report_worker.name == "/aws/lambda/ambrace-dev-report-worker" && aws_cloudwatch_log_group.report_worker.retention_in_days == 14
    error_message = "The worker log group must be managed here, with retention."
  }
  assert {
    condition = (
      toset(data.aws_iam_policy_document.lambda_report_worker.statement[0].actions) == toset(["lambda:InvokeFunction"]) &&
      data.aws_iam_policy_document.lambda_report_worker.statement[0].resources == toset(["arn:aws:lambda:ap-south-1:798299234172:function:ambrace-dev-report-worker"])
    )
    error_message = "The runtime role may start the report worker and no other function."
  }
  assert {
    condition     = var.api_throttling_rate_limit == 50 && var.api_throttling_burst_limit == 100
    error_message = "The API throttle must leave room for a class polling for reports."
  }
}
