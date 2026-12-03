#!/bin/bash
# Formata (na primeira vez) e monta em /data o volume EBS de dados da instância.
# Executado pelo cloud-init antes de o agente ECS iniciar.
set -euo pipefail

DISPOSITIVO=""
for _ in $(seq 1 60); do
  for candidato in /dev/xvdb /dev/sdb /dev/nvme1n1; do
    if [ -b "$candidato" ]; then
      DISPOSITIVO="$(readlink -f "$candidato")"
      break 2
    fi
  done
  sleep 2
done

if [ -z "$DISPOSITIVO" ]; then
  echo "volume de dados nao encontrado" >&2
  exit 1
fi

if ! blkid "$DISPOSITIVO" >/dev/null 2>&1; then
  mkfs.xfs "$DISPOSITIVO"
fi

mkdir -p /data
UUID_VOLUME="$(blkid -s UUID -o value "$DISPOSITIVO")"
if ! grep -q "$UUID_VOLUME" /etc/fstab; then
  echo "UUID=$UUID_VOLUME /data xfs defaults,nofail 0 2" >> /etc/fstab
fi
mountpoint -q /data || mount /data

# A imagem de produção roda como USER 1000 (Dockerfile).
chown 1000:1000 /data
