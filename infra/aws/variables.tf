# --- Geral -------------------------------------------------------------------

variable "regiao" {
  description = "Região AWS onde a infraestrutura é criada."
  type        = string
}

variable "prefixo" {
  description = "Prefixo dos nomes dos recursos."
  type        = string
  default     = "cnpj-loader"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,22}[a-z0-9]$", var.prefixo))
    error_message = "Use de 3 a 24 caracteres: letras minúsculas, dígitos e hífen."
  }
}

variable "tags" {
  description = "Tags adicionais aplicadas a todos os recursos."
  type        = map(string)
  default     = {}
}

# --- Rede --------------------------------------------------------------------

variable "vpc_id" {
  description = "ID da VPC existente onde o security group do Batch é criado."
  type        = string

  validation {
    condition     = can(regex("^vpc-([0-9a-f]{8}|[0-9a-f]{17})$", var.vpc_id))
    error_message = "Informe o ID de uma VPC (vpc-xxxxxxxx)."
  }
}

variable "subnets_privadas_ids" {
  description = "IDs das subnets privadas existentes (na VPC informada) onde o Batch cria instâncias. Todas devem sair pelo NAT de IP fixo liberado no MongoDB."
  type        = list(string)

  validation {
    condition     = length(var.subnets_privadas_ids) >= 1 && alltrue([for s in var.subnets_privadas_ids : can(regex("^subnet-([0-9a-f]{8}|[0-9a-f]{17})$", s))])
    error_message = "Informe ao menos um ID de subnet (subnet-xxxxxxxx)."
  }
}

# --- Segredo -----------------------------------------------------------------

variable "mongodb_uri_secret_arn" {
  description = "ARN completo do segredo no Secrets Manager cujo valor é a MONGODB_URI (texto puro). O segredo é criado fora do Terraform; aqui só é referenciado."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:.+$", var.mongodb_uri_secret_arn))
    error_message = "Informe o ARN de um segredo do Secrets Manager."
  }
}

# --- KMS ---------------------------------------------------------------------
# Chaves existentes (docs/arquitetura.md, seção 10); o Terraform não as cria nem altera as
# key policies, que precisam permitir o uso por IAM na conta.

variable "kms_segredo_arn" {
  description = "ARN da chave KMS existente que criptografa o segredo da MONGODB_URI. A execution role recebe kms:Decrypt nela."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]+$", var.kms_segredo_arn))
    error_message = "Informe o ARN de uma chave KMS (arn:aws:kms:<região>:<conta>:key/<id>)."
  }
}

variable "kms_bucket_raw_arn" {
  description = "ARN da chave KMS existente da criptografia padrão (SSE-KMS) do bucket raw. Deve ser diferente da chave do segredo."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]+$", var.kms_bucket_raw_arn))
    error_message = "Informe o ARN de uma chave KMS (arn:aws:kms:<região>:<conta>:key/<id>)."
  }

  validation {
    condition     = var.kms_bucket_raw_arn != var.kms_segredo_arn
    error_message = "A chave do bucket raw deve ser diferente da chave do segredo."
  }
}

variable "kms_bucket_previa_arn" {
  description = "ARN da chave KMS existente do bucket da prévia, se ele usar SSE-KMS com chave gerenciada pelo cliente. null = nenhuma permissão KMS extra."
  type        = string
  default     = null

  validation {
    condition     = var.kms_bucket_previa_arn == null || can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]+$", var.kms_bucket_previa_arn))
    error_message = "Informe o ARN de uma chave KMS (arn:aws:kms:<região>:<conta>:key/<id>) ou deixe null."
  }
}

# --- Imagem ------------------------------------------------------------------

variable "imagem_tag" {
  description = "Tag da imagem no ECR usada pela job definition."
  type        = string
}

# --- Batch -------------------------------------------------------------------

variable "tipos_instancia" {
  description = "Tipos de instância permitidos no compute environment (8 vCPU / 16 GB)."
  type        = list(string)
  default     = ["c6i.2xlarge", "c6a.2xlarge", "c5.2xlarge"]
}

variable "max_vcpus" {
  description = "maxvCpus do compute environment."
  type        = number
  default     = 16

  validation {
    condition     = var.max_vcpus >= 8 && var.max_vcpus <= 16
    error_message = "Use maxvCpus entre 8 e 16."
  }
}

variable "tamanho_volume_dados_gb" {
  description = "Tamanho do volume EBS gp3 montado em /data nas instâncias."
  type        = number
  default     = 100
}

variable "job_vcpus" {
  description = "vCPUs da job definition."
  type        = number
  default     = 8
}

variable "job_memoria_mib" {
  description = "Memória da job definition, em MiB."
  type        = number
  default     = 14336
}

variable "job_tentativas" {
  description = "retryStrategy.attempts da job definition."
  type        = number
  default     = 3
}

variable "job_timeout_segundos" {
  description = "Timeout de cada tentativa do job."
  type        = number
  default     = 21600
}

# --- Variáveis de ambiente do job (docs/arquitetura.md, seção 9) ---------------

variable "mongodb_db" {
  description = "MONGODB_DB."
  type        = string
  default     = "receita"
}

variable "source_base_url" {
  description = "SOURCE_BASE_URL (WebDAV público da Receita, docs/arquitetura.md, seção 3)."
  type        = string
  default     = "https://arquivos.receitafederal.gov.br/public.php/dav/files/YggdBLfdninEJX9"
}

variable "workers" {
  description = "WORKERS."
  type        = number
  default     = 8
}

variable "batch_size" {
  description = "BATCH_SIZE."
  type        = number
  default     = 5000
}

variable "min_ratio_previous" {
  description = "MIN_RATIO_PREVIOUS."
  type        = number
  default     = 0.98
}

variable "retention" {
  description = "RETENTION."
  type        = number
  default     = 1
}

# --- S3 ----------------------------------------------------------------------

variable "bucket_raw" {
  description = "Nome do bucket S3 raw existente. O Terraform não altera a configuração dele; a job role só acessa o prefixo raw/."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.bucket_raw))
    error_message = "Informe um nome de bucket S3 válido (3 a 63 caracteres: minúsculas, dígitos, ponto e hífen)."
  }
}

variable "bucket_previa" {
  description = "Nome do bucket S3 existente que recebe a prévia (PREVIA_STORAGE_URL), diferente do raw. O Terraform não altera a configuração dele; a job role só escreve no prefixo informado."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.bucket_previa))
    error_message = "Informe um nome de bucket S3 válido (3 a 63 caracteres: minúsculas, dígitos, ponto e hífen)."
  }

  validation {
    condition     = var.bucket_previa != var.bucket_raw
    error_message = "O bucket da prévia deve ser diferente do bucket raw."
  }
}

variable "prefixo_previa" {
  description = "Prefixo, dentro do bucket da prévia, onde o job grava (sem barra no início nem no fim). PREVIA_STORAGE_URL = s3://<bucket_previa>/<prefixo_previa>."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$", var.prefixo_previa))
    error_message = "Use segmentos com letras, dígitos, ponto, hífen ou sublinhado, separados por uma barra, sem barra no início nem no fim."
  }
}

# --- Agendamento -------------------------------------------------------------

variable "agendamento_expressao" {
  description = "Expressão do EventBridge Scheduler (disparo diário)."
  type        = string
  default     = "cron(0 6 * * ? *)"
}

variable "agendamento_fuso" {
  description = "Fuso horário da expressão de agendamento."
  type        = string
  default     = "America/Sao_Paulo"
}

variable "agendamento_habilitado" {
  description = "Liga o agendamento diário. Desligado por padrão: ligue depois de validar a primeira carga."
  type        = bool
  default     = false
}

# --- Observabilidade ---------------------------------------------------------

variable "dias_retencao_logs" {
  description = "Retenção, em dias, do log group do job no CloudWatch."
  type        = number
  default     = 90
}

variable "emails_alerta" {
  description = "E-mails inscritos no tópico SNS de alertas (cada um precisa confirmar a inscrição)."
  type        = list(string)
  default     = []
}
