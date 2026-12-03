# Rede: VPC e subnets privadas já existem (docs/arquitetura.md, seção 10) e saem
# por um NAT com IP fixo, que é o liberado na allowlist de IP do MongoDB. O
# Terraform só cria o security group do Batch na VPC informada.

# Instâncias do Batch: nenhuma entrada; saída só para HTTPS (Receita, ECR, S3,
# CloudWatch, Secrets Manager, ECS) e para o MongoDB (27017).
resource "aws_security_group" "batch" {
  name        = "${var.prefixo}-batch"
  description = "Instancias do AWS Batch do cnpj-loader"
  vpc_id      = var.vpc_id

  tags = {
    Name = "${var.prefixo}-batch"
  }
}

resource "aws_vpc_security_group_egress_rule" "batch_https" {
  security_group_id = aws_security_group.batch.id
  description       = "HTTPS: origem da Receita e APIs AWS"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "batch_mongodb" {
  security_group_id = aws_security_group.batch.id
  description       = "MongoDB (TLS)"
  ip_protocol       = "tcp"
  from_port         = 27017
  to_port           = 27017
  cidr_ipv4         = "0.0.0.0/0"
}
