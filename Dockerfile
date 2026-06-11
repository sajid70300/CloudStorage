# ── Stage 1: Builder ──────────────────────────────────────────────────────────
# Installs all dependencies into /install — nothing else goes to final image
FROM python:3.11-slim AS builder

WORKDIR /app

# Install build deps needed to compile psycopg2 and other C extensions
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir --prefix=/install -r requirements.txt


# ── Stage 2: Runtime ──────────────────────────────────────────────────────────
# Lean final image — only runtime libs, no build tools
FROM python:3.11-slim

WORKDIR /app

# libpq5  — runtime PostgreSQL client library (psycopg2 needs this)
# curl    — used by Docker HEALTHCHECK
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libpq5 \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python packages from builder stage
COPY --from=builder /install /usr/local

# Copy application source code
# .dockerignore should exclude: .env, __pycache__, myenv, .git,
# firebase-service-account.json, tests/, *.pyc, .pytest_cache
COPY . .

# Create non-root user for security — never run as root in production
RUN useradd -m -u 1001 appuser \
    && chown -R appuser:appuser /app

USER appuser

# Health check — Docker will restart the container if this fails 3 times
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

EXPOSE 8000

# Default command — overridden by docker-compose.yml for celery services
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]