# EventBridge Scheduler: submete o job diariamente. O job descobre sozinho se há
# competência nova; se não houver, sai com sucesso (docs/arquitetura.md, seção 5).

resource "aws_scheduler_schedule" "diario" {
  name                         = "${var.prefixo}-diario"
  state                        = var.agendamento_habilitado ? "ENABLED" : "DISABLED"
  schedule_expression          = var.agendamento_expressao
  schedule_expression_timezone = var.agendamento_fuso

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = "arn:${data.aws_partition.atual.partition}:scheduler:::aws-sdk:batch:submitJob"
    role_arn = aws_iam_role.agendador.arn

    input = jsonencode({
      JobName       = "${var.prefixo}-run"
      JobQueue      = aws_batch_job_queue.principal.arn
      JobDefinition = aws_batch_job_definition.job.arn_prefix
    })

    retry_policy {
      maximum_retry_attempts       = 3
      maximum_event_age_in_seconds = 3600
    }
  }
}
