output "ecr_repository_url" {
  description = "URL do repositório ECR da imagem do job."
  value       = aws_ecr_repository.job.repository_url
}

output "bucket_raw" {
  description = "Nome do bucket raw (existente, informado por variável)."
  value       = var.bucket_raw
}

output "raw_storage_url" {
  description = "Valor de RAW_STORAGE_URL passado ao job."
  value       = local.raw_storage_url
}

output "previa_storage_url" {
  description = "Valor de PREVIA_STORAGE_URL passado ao job."
  value       = local.previa_storage_url
}

output "security_group_batch_id" {
  description = "ID do security group das instâncias do Batch."
  value       = aws_security_group.batch.id
}

output "job_queue_arn" {
  description = "ARN da fila do Batch (para submeter jobs avulsos, ex.: swap --to)."
  value       = aws_batch_job_queue.principal.arn
}

output "job_definition_arn" {
  description = "ARN da revisão atual da job definition."
  value       = aws_batch_job_definition.job.arn
}

output "sns_alertas_arn" {
  description = "ARN do tópico SNS de alertas."
  value       = aws_sns_topic.alertas.arn
}
