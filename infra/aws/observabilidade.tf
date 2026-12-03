# Logs do job no CloudWatch e alerta de job FAILED via SNS (docs/arquitetura.md, seção 10).

resource "aws_cloudwatch_log_group" "job" {
  name              = "/aws/batch/${var.prefixo}"
  retention_in_days = var.dias_retencao_logs
}

resource "aws_sns_topic" "alertas" {
  name = "${var.prefixo}-alertas"
}

data "aws_iam_policy_document" "sns_alertas" {
  statement {
    sid       = "EventBridgePublica"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alertas.arn]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.job_falhou.arn]
    }
  }
}

resource "aws_sns_topic_policy" "alertas" {
  arn    = aws_sns_topic.alertas.arn
  policy = data.aws_iam_policy_document.sns_alertas.json
}

resource "aws_sns_topic_subscription" "email" {
  for_each = toset(var.emails_alerta)

  topic_arn = aws_sns_topic.alertas.arn
  protocol  = "email"
  endpoint  = each.value
}

# O evento FAILED só é emitido quando o job esgota as tentativas da retryStrategy.
resource "aws_cloudwatch_event_rule" "job_falhou" {
  name        = "${var.prefixo}-job-falhou"
  description = "Job do cnpj-loader terminou em FAILED"

  event_pattern = jsonencode({
    source      = ["aws.batch"]
    detail-type = ["Batch Job State Change"]
    detail = {
      status   = ["FAILED"]
      jobQueue = [aws_batch_job_queue.principal.arn]
    }
  })
}

resource "aws_cloudwatch_event_target" "job_falhou_sns" {
  rule = aws_cloudwatch_event_rule.job_falhou.name
  arn  = aws_sns_topic.alertas.arn

  input_transformer {
    input_paths = {
      job    = "$.detail.jobName"
      id     = "$.detail.jobId"
      motivo = "$.detail.statusReason"
    }
    input_template = "\"cnpj-loader: job <job> (<id>) falhou: <motivo>\""
  }
}
