resource "aws_dynamodb_table" "sessions" {
  # Fixed capacity: 15 read and 5 write units here, 5/5 on the memory table. Each
  # environment has its own account, so that is 20 read and 10 write units an
  # account, within the 25/25 provisioned free allowance if other account usage
  # and eligibility permit.
  # Reads are 15 because a client asks for its report until it is ready, and each
  # ask is two reads (account check, then the viva): a class of 40 asking every
  # 5 seconds is 16 reads a second (docs/background-reports-design.md, 5.6).
  # This is a low-traffic starting point for small items, not guaranteed throughput
  # for the application's size limits. Reassess before automatic transcript storage;
  # history queries consume capacity for full items, including stored transcripts.
  # No autoscaling: sustained traffic is throttled rather than increasing spend.
  # Raise capacity or enable bounded scaling through Actions after measuring
  # throttling/latency, item sizes, and agreeing a monthly operating budget.
  name           = "${local.name_prefix}-sessions"
  billing_mode   = "PROVISIONED"
  read_capacity  = 15
  write_capacity = 5
  hash_key       = "pk"
  range_key      = "sk"
  table_class    = "STANDARD"

  # Prevent accidental PROD table deletion; this is not a backup or recovery plan.
  deletion_protection_enabled = var.environment == "prod"

  # Optional features are deliberately omitted, so provider defaults keep them off:
  # - PITR/backups: enable when history needs an agreed recovery window and budget,
  #   even at low traffic; load is not the reason to defer data-loss protection.
  # - Streams: enable only for a concrete event consumer, not for basic CRUD.
  # - Replicas: add only for multi-region availability/latency requirements with
  #   funding for replicated writes and storage in every participating Region.
  # - Customer-managed KMS: use only for required key control/auditing; the default
  #   AWS-owned key already encrypts the table without a separate KMS-key charge.
  # - TTL: off to retain history; enable only after defining a retention policy.
  #   TTL itself is not a paid backup and must not replace lifecycle reconciliation.
  # No secondary indexes: current keys serve all access patterns. Add an index
  # only for a new measured query need, accounting for its storage/write capacity.

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

}

# Derived learner records: one item per student and chapter, built from viva
# reports. 5/5: it is read once per viva start and report, never polled. Same
# protection and omitted features as the sessions table.
resource "aws_dynamodb_table" "memory" {
  name           = "${local.name_prefix}-memory"
  billing_mode   = "PROVISIONED"
  read_capacity  = 5
  write_capacity = 5
  hash_key       = "pk"
  range_key      = "sk"
  table_class    = "STANDARD"

  deletion_protection_enabled = var.environment == "prod"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }
}

resource "aws_iam_role_policy" "lambda_sessions" {
  name   = "${local.name_prefix}-lambda-sessions"
  role   = aws_iam_role.lambda_runtime.id
  policy = data.aws_iam_policy_document.lambda_sessions.json
}

data "aws_iam_policy_document" "lambda_sessions" {
  statement {
    sid = "SessionsForThisEnvironment"
    actions = [
      "dynamodb:GetItem",
      # Reads the groups listed for an educator or a student in one request.
      "dynamodb:BatchGetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:Query",
      "dynamodb:DeleteItem",
      # Account deletion removes a user's items 25 at a time.
      "dynamodb:BatchWriteItem",
      # A set viva's result is recorded only while the viva and the student's
      # membership still exist: two condition checks in one transaction.
      "dynamodb:ConditionCheckItem",
    ]
    resources = [aws_dynamodb_table.sessions.arn]
  }
}

resource "aws_iam_role_policy" "lambda_memory" {
  name   = "${local.name_prefix}-lambda-memory"
  role   = aws_iam_role.lambda_runtime.id
  policy = data.aws_iam_policy_document.lambda_memory.json
}

data "aws_iam_policy_document" "lambda_memory" {
  statement {
    sid = "MemoryForThisEnvironment"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:Query",
      "dynamodb:DeleteItem",
      # Account deletion removes a user's records 25 at a time.
      "dynamodb:BatchWriteItem",
    ]
    resources = [aws_dynamodb_table.memory.arn]
  }
}

output "memory_table_name" {
  value = aws_dynamodb_table.memory.name
}

output "sessions_table_name" {
  value = aws_dynamodb_table.sessions.name
}
