# Copilot Doc Indexer — image pour Synology (linux/amd64)
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    UV_NO_CACHE=1 \
    DATA_DIR=/data \
    NAS_ROOT=/nas \
    DOCLING_ARTIFACTS_PATH=/data/models \
    HF_HOME=/data/models/hf \
    OMP_NUM_THREADS=4 \
    TZ=Europe/Paris \
    PORT=8080

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl libgl1 libglib2.0-0 tzdata \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /usr/local/bin/uv

WORKDIR /app
# PyTorch CPU uniquement (évite ~2 Go de bibliothèques CUDA inutiles sur un NAS)
RUN uv pip install --system --index-url https://download.pytorch.org/whl/cpu torch torchvision
COPY pyproject.toml ./
COPY src ./src
RUN uv pip install --system --extra-index-url https://download.pytorch.org/whl/cpu \
      --index-strategy unsafe-best-match ".[docling]"

ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
LABEL org.opencontainers.image.version=${APP_VERSION}

VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s CMD curl -fsS http://localhost:8080/healthz || exit 1
CMD ["python", "-m", "indexer.main"]
