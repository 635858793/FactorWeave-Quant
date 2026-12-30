# FactorWeave-Quant API image (deployment path).
# Build from repo root: docker build -f deployment/docker/Dockerfile .
# Kept in sync with Dockerfile.backend: base deps only, uvicorn api_server,
# health on /api/health:8000. The previous version referenced files that do
# not exist in this repo (requirements-prod.txt, requirements-test.txt,
# deployment.scripts.start_development, deployment/scripts/entrypoint.sh)
# and health-checked a port/path nothing serves, so it could never build.
FROM python:3.11-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends gcc g++ \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-lock-base.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements-lock-base.txt
COPY . .
RUN mkdir -p data logs cache backups && useradd -m appuser && chown -R appuser /app
USER appuser
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=5)" || exit 1
CMD ["uvicorn", "api_server:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS testing
USER root
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
# .dockerignore excludes tests/ from the base context; the testing
# stage must copy them explicitly or pytest collects nothing.
COPY tests/ ./tests/
RUN chown -R appuser /app/tests
USER appuser
CMD ["python", "-m", "pytest", "tests/test_causal_no_lookahead.py", "tests/test_quant_rules_all.py", "tests/test_cost_model.py", "-q"]
