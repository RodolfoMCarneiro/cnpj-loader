# Bucket raw: já existe e não é criado nem configurado aqui (docs/arquitetura.md, seção 10).
# Expiração de raw/, criptografia e bloqueio de acesso público ficam com quem
# administra o bucket. O job grava os zips em raw/AAAA-MM/arquivo.zip.
#
# Bucket da prévia: também existente e não configurado aqui; o job só escreve
# em <prefixo_previa>/AAAA-MM/ (docs/arquitetura.md, seção 5).

data "aws_caller_identity" "atual" {}

data "aws_partition" "atual" {}

locals {
  bucket_raw_arn  = "arn:${data.aws_partition.atual.partition}:s3:::${var.bucket_raw}"
  prefixo_raw     = "raw/"
  raw_storage_url = "s3://${var.bucket_raw}/${trimsuffix(local.prefixo_raw, "/")}"

  bucket_previa_arn  = "arn:${data.aws_partition.atual.partition}:s3:::${var.bucket_previa}"
  previa_storage_url = "s3://${var.bucket_previa}/${var.prefixo_previa}"
}
