# ==============================================================================
# One account per person on the web (AMBRACE-118)
# ==============================================================================
# The first time a Google account signs in through Cognito's hosted page,
# Cognito asks this Lambda before it makes a user. If an email/password user
# already has the same verified Gmail address, Google is linked to that user
# instead, so the person keeps one account (app/google_sign_in/pre_sign_up.py).
# The Android app gets the same result through the API (google_sign_in.tf).
#
# Every sign-up in the pool passes through this trigger, email and password
# ones too; those are returned untouched.
#
# Cost: Lambda free tier; one short invocation per sign-up.

locals {
  google_web_link_function = "${local.name_prefix}-google-web-link"
}

resource "aws_cloudwatch_log_group" "google_web_link" {
  name              = "/aws/lambda/${local.google_web_link_function}"
  retention_in_days = var.log_retention_in_days
}

resource "aws_iam_role" "google_web_link" {
  name                 = local.google_web_link_function
  description          = "Execution role for ${local.google_web_link_function}"
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = local.runtime_boundary_arn
}

resource "aws_iam_role_policy" "google_web_link_logging" {
  name   = "${local.google_web_link_function}-logging"
  role   = aws_iam_role.google_web_link.id
  policy = data.aws_iam_policy_document.google_web_link_logging.json
}

data "aws_iam_policy_document" "google_web_link_logging" {
  statement {
    sid       = "LambdaLogEvents"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.google_web_link.arn}:*"]
  }
}

# Read one user by its sign-in name and link Google to it, on this
# environment's user pool only. It cannot search the pool, create, change or
# delete anyone.
#
# Not in the function's depends_on: the user pool names the function and this
# policy names the user pool, which would be a circle.
resource "aws_iam_role_policy" "google_web_link_cognito" {
  name   = "${local.google_web_link_function}-cognito"
  role   = aws_iam_role.google_web_link.id
  policy = data.aws_iam_policy_document.google_web_link_cognito.json
}

data "aws_iam_policy_document" "google_web_link_cognito" {
  statement {
    sid    = "LinkGoogleToUsersOfThisPool"
    effect = "Allow"
    actions = [
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminLinkProviderForUser",
    ]
    resources = [aws_cognito_user_pool.main.arn]
  }
}

# The same artifact as the API, entered through a plain Python handler: no web
# adapter, no application settings, no secrets. The user pool is named in each
# event Cognito sends.
resource "aws_lambda_function" "google_web_link" {
  function_name = local.google_web_link_function
  description   = "Cognito pre sign-up trigger: links a first Google sign-in to the email/password user with the same address"
  role          = aws_iam_role.google_web_link.arn

  runtime       = "python3.13"
  architectures = ["arm64"]
  handler       = "app.google_sign_in.pre_sign_up.handler"

  memory_size = 512
  # Cognito waits five seconds for a trigger.
  timeout = 5

  filename         = "${path.module}/${var.lambda_artifact_path}"
  source_code_hash = filebase64sha256("${path.module}/${var.lambda_artifact_path}")

  depends_on = [
    aws_cloudwatch_log_group.google_web_link,
    aws_iam_role_policy.google_web_link_logging,
  ]
}

# Only Cognito, for a user pool of this account and region, may invoke it. The
# event is trusted because Cognito built it, so no person or other role should
# ever be given lambda:InvokeFunction on this function.
#
# The pool is named by pattern, not by reference, so that the pool can wait for
# this permission (depends_on in cognito.tf): every sign-up passes through the
# trigger, and a pool that calls a function it may not invoke refuses them all.
# Each account holds one environment's pool.
resource "aws_lambda_permission" "google_web_link_cognito" {
  statement_id   = "AllowCognitoInvoke"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.google_web_link.function_name
  principal      = "cognito-idp.amazonaws.com"
  source_account = local.account_id
  source_arn     = "arn:aws:cognito-idp:${local.aws_region}:${local.account_id}:userpool/*"
}
