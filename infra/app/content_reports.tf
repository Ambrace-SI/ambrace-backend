# ==============================================================================
# AI content reports reach a person (AMBRACE-114)
# ==============================================================================
#
# A student can report something Ambrace said. The backend keeps the report in
# DynamoDB (USER#<uid> / FLAG#<sid>#...) and writes one log line:
#
#   event=ai_content_reported reason=<reason> where=<live|report> session_id=<sid>
#
# This filter counts those lines and the alarm emails the team when one
# arrives. The email holds no report; it says to look. How to read a report:
# ambrace-backend/docs/content-reports.md.
#
# Free at this scale: one custom metric, one alarm and email notifications are
# within the CloudWatch and SNS free tiers.

locals {
  content_report_alerts_on = var.content_report_alert_email != ""
}

resource "aws_cloudwatch_log_metric_filter" "content_reports" {
  name           = "${local.name_prefix}-ai-content-reports"
  log_group_name = aws_cloudwatch_log_group.lambda.name
  pattern        = "\"event=ai_content_reported\""

  metric_transformation {
    name          = "AiContentReports"
    namespace     = "Ambrace/${var.environment}"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_sns_topic" "content_reports" {
  name = "${local.name_prefix}-ai-content-reports"
}

# AWS emails a confirmation link first; nothing arrives until it is clicked.
resource "aws_sns_topic_subscription" "content_reports_email" {
  count     = local.content_report_alerts_on ? 1 : 0
  topic_arn = aws_sns_topic.content_reports.arn
  protocol  = "email"
  endpoint  = var.content_report_alert_email
}

resource "aws_cloudwatch_metric_alarm" "content_reports" {
  alarm_name          = "${local.name_prefix}-ai-content-reported"
  alarm_description   = "A student reported something Ambrace said. Read it: ambrace-backend/docs/content-reports.md"
  namespace           = "Ambrace/${var.environment}"
  metric_name         = aws_cloudwatch_log_metric_filter.content_reports.metric_transformation[0].name
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.content_reports.arn]
}
