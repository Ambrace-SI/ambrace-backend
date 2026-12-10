# ==============================================================================
# Native Google sign-in for the Android app (AMBRACE-119)
# ==============================================================================
# The app gets a Google ID token from Android's own account sheet (no browser)
# and signs in through Cognito's custom flow. Cognito asks this Lambda three
# times per sign-in (define, create, verify); the verify step checks the Google
# token and that it belongs to the user being signed in
# (app/google_sign_in/triggers.py).
#
# Switched on per environment by listing the Google *Android* OAuth client ids
# in google_android_client_ids. While the list is empty none of this exists,
# the user pool has no triggers and the mobile client does not allow the custom
# flow: the app then offers email and password only.
#
# The web client never allows the custom flow, so web sign-in does not pass
# through this Lambda at all.
#
# Cost: Lambda free tier; a sign-in is three short invocations.

locals {
  native_google_enabled   = length(var.google_android_client_ids) > 0
  google_sign_in_function = "${local.name_prefix}-google-sign-in"

  # Public identifiers. The web client id is read from the same SSM value the
  # user pool's Google provider uses; a client id is not a secret (it is in
  # every sign-in URL), only the client secret beside it is.
  google_sign_in_environment = {
    GOOGLE_OAUTH_WEB_CLIENT_ID = nonsensitive(local.google_oauth.client_id)
    GOOGLE_ANDROID_CLIENT_IDS  = join(",", var.google_android_client_ids)
  }
}

resource "aws_cloudwatch_log_group" "google_sign_in" {
  count = local.native_google_enabled ? 1 : 0

  name              = "/aws/lambda/${local.google_sign_in_function}"
  retention_in_days = var.log_retention_in_days
}

# This role can write its own logs and nothing else: checking a Google token
# needs no AWS permission at all.
resource "aws_iam_role" "google_sign_in" {
  count = local.native_google_enabled ? 1 : 0

  name                 = local.google_sign_in_function
  description          = "Execution role for ${local.google_sign_in_function}"
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = local.runtime_boundary_arn
}

resource "aws_iam_role_policy" "google_sign_in_logging" {
  count = local.native_google_enabled ? 1 : 0

  name   = "${local.google_sign_in_function}-logging"
  role   = aws_iam_role.google_sign_in[0].id
  policy = data.aws_iam_policy_document.google_sign_in_logging[0].json
}

data "aws_iam_policy_document" "google_sign_in_logging" {
  count = local.native_google_enabled ? 1 : 0

  statement {
    sid       = "LambdaLogEvents"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.google_sign_in[0].arn}:*"]
  }
}

# The same artifact as the API, entered through a plain Python handler: no web
# adapter, no application settings, no secrets.
resource "aws_lambda_function" "google_sign_in" {
  count = local.native_google_enabled ? 1 : 0

  function_name = local.google_sign_in_function
  description   = "Cognito custom sign-in triggers: verifies a Google ID token from the Android app"
  role          = aws_iam_role.google_sign_in[0].arn

  runtime       = "python3.13"
  architectures = ["arm64"]
  handler       = "app.google_sign_in.triggers.handler"

  memory_size = 512
  # Cognito waits five seconds for a trigger.
  timeout = 5

  filename         = "${path.module}/${var.lambda_artifact_path}"
  source_code_hash = filebase64sha256("${path.module}/${var.lambda_artifact_path}")

  environment {
    variables = local.google_sign_in_environment
  }

  lifecycle {
    # Tokens are checked against the Google web client, so it must be the real
    # one before this is switched on.
    precondition {
      condition     = local.google_oauth.client_id != local.google_oauth_placeholder_client_id
      error_message = "Set the real Google credentials in the google_oauth SSM parameter before listing google_android_client_ids."
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.google_sign_in,
    aws_iam_role_policy.google_sign_in_logging,
  ]
}

# Only this environment's user pool may invoke it.
resource "aws_lambda_permission" "google_sign_in_cognito" {
  count = local.native_google_enabled ? 1 : 0

  statement_id  = "AllowCognitoInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.google_sign_in[0].function_name
  principal     = "cognito-idp.amazonaws.com"
  source_arn    = aws_cognito_user_pool.main.arn
}

# The endpoint is public (the caller is not signed in yet) and can create
# users, so it gets its own, lower ceiling inside the API-wide one. API Gateway
# enforces it for every Lambda instance together, which the in-process limiter
# in the app (per instance, per address) cannot. A route's settings need the
# route to exist by name; it goes to the same Lambda as every other path.
locals {
  google_sign_in_route_key = "POST /api/v1/auth/google"
}

resource "aws_apigatewayv2_route" "google_sign_in" {
  count = local.native_google_enabled ? 1 : 0

  api_id    = aws_apigatewayv2_api.http_api.id
  route_key = local.google_sign_in_route_key
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

# The API side (POST /api/v1/auth/google): find the user a Google account
# belongs to, or create one and link Google to it. Only on this environment's
# user pool. It reads one user at a time and cannot search the pool or delete
# anyone (account deletion has its own policy).
resource "aws_iam_role_policy" "lambda_cognito_google_sign_in" {
  count = local.native_google_enabled ? 1 : 0

  name   = "${local.name_prefix}-lambda-cognito-google-sign-in"
  role   = aws_iam_role.lambda_runtime.id
  policy = data.aws_iam_policy_document.lambda_cognito_google_sign_in.json
}

data "aws_iam_policy_document" "lambda_cognito_google_sign_in" {
  statement {
    sid    = "PrepareGoogleUsersOfThisPool"
    effect = "Allow"
    actions = [
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminCreateUser",
      "cognito-idp:AdminSetUserPassword",
      "cognito-idp:AdminLinkProviderForUser",
    ]
    resources = [aws_cognito_user_pool.main.arn]
  }
}
