# ==============================================================================
# Report worker (AMBRACE-126, docs/background-reports-design.md)
# ==============================================================================
# POST /viva/{id}/feedback no longer waits for the evaluation model. The API
# function starts this one (an asynchronous invoke carrying two ids and a lease)
# and answers "pending"; the worker writes the report or a failure mark.
#
# Same artifact, same role and same application settings as the API, entered
# through a plain Python handler: no web adapter. No queue and no new table.
#
# Cost: one run per report, expected to stay in the Lambda free tier.

locals {
  report_worker_function = "${local.name_prefix}-report-worker"
}

resource "aws_cloudwatch_log_group" "report_worker" {
  name              = "/aws/lambda/${local.report_worker_function}"
  retention_in_days = var.log_retention_in_days
}

resource "aws_lambda_function" "report_worker" {
  function_name = local.report_worker_function
  description   = "Writes a viva's feedback report in the background, started by the API"
  role          = aws_iam_role.lambda_runtime.arn

  runtime       = "python3.13"
  architectures = ["arm64"]
  handler       = "app.report_worker.handler"

  memory_size = var.lambda_memory_size
  # The whole evaluation is capped at 105 seconds in the app; the run lease
  # (130 seconds) outlives this timeout.
  timeout = 120

  filename         = "${path.module}/${var.lambda_artifact_path}"
  source_code_hash = filebase64sha256("${path.module}/${var.lambda_artifact_path}")

  environment {
    variables = local.application_environment
  }

  depends_on = [
    aws_cloudwatch_log_group.report_worker,
    aws_iam_role_policy.lambda_report_worker,
    aws_iam_role_policy.lambda_logging,
    aws_iam_role_policy.lambda_ssm_read,
    aws_iam_role_policy.lambda_sessions,
    aws_iam_role_policy.lambda_memory,
    aws_iam_role_policy.lambda_cognito_delete_user,
    aws_iam_role_policy.lambda_cognito_google_sign_in,
    # The app reads these parameters at import time and fails closed without them.
    aws_ssm_parameter.google_api_key,
    aws_ssm_parameter.anthropic_api_key,
  ]
}

# The runtime role is shared by the API and the worker: the API starts the
# worker, and the worker writes to its own log group. Only this one function
# can be invoked.
resource "aws_iam_role_policy" "lambda_report_worker" {
  name   = "${local.name_prefix}-lambda-report-worker"
  role   = aws_iam_role.lambda_runtime.id
  policy = data.aws_iam_policy_document.lambda_report_worker.json
}

data "aws_iam_policy_document" "lambda_report_worker" {
  statement {
    sid     = "StartReportWorker"
    effect  = "Allow"
    actions = ["lambda:InvokeFunction"]
    # Built from the name, not aws_lambda_function.report_worker.arn: the
    # function depends on this policy, so the attribute would be a cycle.
    resources = [
      "arn:aws:lambda:${local.aws_region}:${local.account_id}:function:${local.report_worker_function}"
    ]
  }

  statement {
    sid       = "ReportWorkerLogEvents"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.report_worker.arn}:*"]
  }
}
