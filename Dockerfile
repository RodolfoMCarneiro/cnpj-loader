# Imagem de produção (docs/arquitetura.md, seção 9). Só leva o pyproject.toml e o
# src/ (ver .dockerignore); dependências de desenvolvimento ficam no Dockerfile.dev.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

WORKDIR /app
COPY pyproject.toml .
COPY src/ src/
RUN pip install . \
    && rm -rf build src \
    && mkdir /data \
    && chown 1000:1000 /data

# UID 1000: dono do volume /data montado pelo Batch (infra/aws, user data).
USER 1000
ENTRYPOINT ["python", "-m", "cnpj_loader.cli"]
CMD ["run"]
