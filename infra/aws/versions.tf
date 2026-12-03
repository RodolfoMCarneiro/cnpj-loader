terraform {
  # Versão exata: a mesma da imagem Docker hashicorp/terraform usada em fmt/validate.
  required_version = "= 1.13.5"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.regiao

  default_tags {
    tags = merge(var.tags, {
      Projeto = "cnpj-loader"
    })
  }
}
