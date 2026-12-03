# Papéis do job (docs/arquitetura.md, seção 10):
# - instance role: padrão ECS, nas instâncias do compute environment;
# - execution role: leitura do segredo (e kms:Decrypt na chave dele), pull no ECR
#   e escrita de logs;
# - job role: leitura/escrita apenas no prefixo raw/ do bucket raw, escrita apenas
#   no prefixo da prévia do bucket da prévia, e kms:Decrypt/GenerateDataKey na
#   chave de cada bucket (a da prévia só se informada).
# As key policies das chaves (fora deste Terraform) precisam permitir o uso por IAM.

data "aws_iam_policy_document" "assume_ec2" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "assume_ecs_tasks" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.atual.account_id]
    }
  }
}

# --- Instance role -----------------------------------------------------------

resource "aws_iam_role" "instancia" {
  name               = "${var.prefixo}-instancia"
  assume_role_policy = data.aws_iam_policy_document.assume_ec2.json
}

resource "aws_iam_role_policy_attachment" "instancia_ecs" {
  role       = aws_iam_role.instancia.name
  policy_arn = "arn:${data.aws_partition.atual.partition}:iam::aws:policy/service-role/AmazonEC2ContainerServiceforEC2Role"
}

resource "aws_iam_instance_profile" "instancia" {
  name = "${var.prefixo}-instancia"
  role = aws_iam_role.instancia.name
}

# --- Execution role ----------------------------------------------------------

resource "aws_iam_role" "execucao" {
  name               = "${var.prefixo}-execucao"
  assume_role_policy = data.aws_iam_policy_document.assume_ecs_tasks.json
}

data "aws_iam_policy_document" "execucao" {
  statement {
    sid       = "LerSegredoMongo"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [var.mongodb_uri_secret_arn]
  }

  statement {
    sid       = "DecriptarSegredoMongo"
    actions   = ["kms:Decrypt"]
    resources = [var.kms_segredo_arn]
  }

  statement {
    sid       = "TokenEcr"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "PullEcr"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer",
    ]
    resources = [aws_ecr_repository.job.arn]
  }

  statement {
    sid = "EscreverLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.job.arn}:*"]
  }
}

resource "aws_iam_role_policy" "execucao" {
  name   = "execucao"
  role   = aws_iam_role.execucao.id
  policy = data.aws_iam_policy_document.execucao.json
}

# --- Job role ----------------------------------------------------------------

resource "aws_iam_role" "job" {
  name               = "${var.prefixo}-job"
  assume_role_policy = data.aws_iam_policy_document.assume_ecs_tasks.json
}

data "aws_iam_policy_document" "job" {
  statement {
    sid       = "ListarSomenteRaw"
    actions   = ["s3:ListBucket"]
    resources = [local.bucket_raw_arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = [local.prefixo_raw, "${local.prefixo_raw}*"]
    }
  }

  statement {
    sid = "LerEscreverSomenteRaw"
    actions = [
      "s3:GetObject",
      "s3:PutObject",
      "s3:AbortMultipartUpload",
      "s3:ListMultipartUploadParts",
    ]
    resources = ["${local.bucket_raw_arn}/${local.prefixo_raw}*"]
  }

  statement {
    sid = "KmsBucketRaw"
    actions = [
      "kms:Decrypt",
      "kms:GenerateDataKey",
    ]
    resources = [var.kms_bucket_raw_arn]
  }
}

resource "aws_iam_role_policy" "job" {
  name   = "raw-s3"
  role   = aws_iam_role.job.id
  policy = data.aws_iam_policy_document.job.json
}

# Prévia: só escrita no prefixo, sem leitura nem listagem do bucket.
data "aws_iam_policy_document" "job_previa" {
  statement {
    sid = "EscreverSomentePrevia"
    actions = [
      "s3:PutObject",
      "s3:AbortMultipartUpload",
      "s3:ListMultipartUploadParts",
    ]
    resources = ["${local.bucket_previa_arn}/${var.prefixo_previa}/*"]
  }

  dynamic "statement" {
    for_each = var.kms_bucket_previa_arn == null ? [] : [var.kms_bucket_previa_arn]

    content {
      sid = "KmsBucketPrevia"
      actions = [
        "kms:Decrypt",
        "kms:GenerateDataKey",
      ]
      resources = [statement.value]
    }
  }
}

resource "aws_iam_role_policy" "job_previa" {
  name   = "previa-s3"
  role   = aws_iam_role.job.id
  policy = data.aws_iam_policy_document.job_previa.json
}

# --- EventBridge Scheduler ---------------------------------------------------

data "aws_iam_policy_document" "assume_scheduler" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.atual.account_id]
    }
  }
}

resource "aws_iam_role" "agendador" {
  name               = "${var.prefixo}-agendador"
  assume_role_policy = data.aws_iam_policy_document.assume_scheduler.json
}

data "aws_iam_policy_document" "agendador" {
  statement {
    sid     = "SubmeterJob"
    actions = ["batch:SubmitJob"]
    resources = [
      aws_batch_job_queue.principal.arn,
      aws_batch_job_definition.job.arn_prefix,
      "${aws_batch_job_definition.job.arn_prefix}:*",
    ]
  }
}

resource "aws_iam_role_policy" "agendador" {
  name   = "submeter-job"
  role   = aws_iam_role.agendador.id
  policy = data.aws_iam_policy_document.agendador.json
}
