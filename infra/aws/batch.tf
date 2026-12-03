# AWS Batch (docs/arquitetura.md, seção 10): compute environment gerenciado EC2
# On-Demand, minvCpus=0, launch template com EBS gp3 em /data, fila e job definition.

locals {
  dispositivo_dados = "/dev/xvdb"
  caminho_dados     = "/data"

  # O Batch exige user data em formato MIME multipart no launch template.
  user_data = join("\n", [
    "MIME-Version: 1.0",
    "Content-Type: multipart/mixed; boundary=\"==LIMITE==\"",
    "",
    "--==LIMITE==",
    "Content-Type: text/x-shellscript; charset=\"us-ascii\"",
    "",
    trimspace(file("${path.module}/templates/montar_data.sh")),
    "",
    "--==LIMITE==--",
    "",
  ])
}

resource "aws_launch_template" "batch" {
  name                   = "${var.prefixo}-batch"
  update_default_version = true
  user_data              = base64encode(local.user_data)

  block_device_mappings {
    device_name = local.dispositivo_dados

    ebs {
      volume_type           = "gp3"
      volume_size           = var.tamanho_volume_dados_gb
      encrypted             = true
      delete_on_termination = true
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  tag_specifications {
    resource_type = "volume"

    tags = merge(var.tags, {
      Projeto = "cnpj-loader"
      Name    = "${var.prefixo}-dados"
    })
  }
}

resource "aws_batch_compute_environment" "principal" {
  name = var.prefixo
  type = "MANAGED"

  compute_resources {
    type                = "EC2"
    allocation_strategy = "BEST_FIT_PROGRESSIVE"

    min_vcpus = 0
    max_vcpus = var.max_vcpus

    instance_type      = var.tipos_instancia
    instance_role      = aws_iam_instance_profile.instancia.arn
    subnets            = var.subnets_privadas_ids
    security_group_ids = [aws_security_group.batch.id]

    ec2_configuration {
      image_type = "ECS_AL2023"
    }

    launch_template {
      launch_template_id = aws_launch_template.batch.id
      version            = aws_launch_template.batch.latest_version
    }

    tags = merge(var.tags, {
      Projeto = "cnpj-loader"
      Name    = "${var.prefixo}-batch"
    })
  }

  depends_on = [
    aws_iam_role_policy_attachment.instancia_ecs,
  ]
}

resource "aws_batch_job_queue" "principal" {
  name     = var.prefixo
  state    = "ENABLED"
  priority = 1

  compute_environment_order {
    order               = 1
    compute_environment = aws_batch_compute_environment.principal.arn
  }
}

resource "aws_batch_job_definition" "job" {
  name                  = var.prefixo
  type                  = "container"
  platform_capabilities = ["EC2"]
  propagate_tags        = true

  retry_strategy {
    attempts = var.job_tentativas
  }

  timeout {
    attempt_duration_seconds = var.job_timeout_segundos
  }

  container_properties = jsonencode({
    image            = "${aws_ecr_repository.job.repository_url}:${var.imagem_tag}"
    command          = ["run"]
    executionRoleArn = aws_iam_role.execucao.arn
    jobRoleArn       = aws_iam_role.job.arn

    resourceRequirements = [
      { type = "VCPU", value = tostring(var.job_vcpus) },
      { type = "MEMORY", value = tostring(var.job_memoria_mib) },
    ]

    # Segredo referenciado por ARN; o valor nunca passa pelo Terraform.
    secrets = [
      { name = "MONGODB_URI", valueFrom = var.mongodb_uri_secret_arn },
    ]

    environment = [
      { name = "MONGODB_DB", value = var.mongodb_db },
      { name = "SOURCE_BASE_URL", value = var.source_base_url },
      { name = "RAW_STORAGE_URL", value = local.raw_storage_url },
      { name = "PREVIA_STORAGE_URL", value = local.previa_storage_url },
      { name = "WORK_DIR", value = local.caminho_dados },
      { name = "WORKERS", value = tostring(var.workers) },
      { name = "BATCH_SIZE", value = tostring(var.batch_size) },
      { name = "MIN_RATIO_PREVIOUS", value = tostring(var.min_ratio_previous) },
      { name = "RETENTION", value = tostring(var.retention) },
      { name = "AWS_DEFAULT_REGION", value = var.regiao },
    ]

    volumes = [
      { name = "dados", host = { sourcePath = local.caminho_dados } },
    ]

    mountPoints = [
      { sourceVolume = "dados", containerPath = local.caminho_dados, readOnly = false },
    ]

    readonlyRootFilesystem = false
    privileged             = false

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.job.name
        "awslogs-region"        = var.regiao
        "awslogs-stream-prefix" = var.prefixo
      }
    }
  })
}
