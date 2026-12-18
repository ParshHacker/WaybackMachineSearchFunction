# syntax=docker/dockerfile:1
# Build from the repository root: docker build -f deploy/Dockerfile -t pastsearch:local .
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin pastsearch \
    && mkdir -p /data /ledger && chown pastsearch:pastsearch /data /ledger
WORKDIR /app
COPY pyproject.toml ./
COPY pastsearch ./pastsearch
RUN pip install --no-cache-dir .
USER pastsearch
ENV PASTSEARCH_ARCHIVE_ROOT=/data PASTSEARCH_MODELS_ROOT=/data/models \
    PASTSEARCH_BIND_HOST=0.0.0.0 PASTSEARCH_BIND_PORT=8000 PASTSEARCH_MODE=shared
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"]
CMD ["python", "-m", "pastsearch.serve"]
