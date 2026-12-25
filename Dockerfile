FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Create a dedicated non-root user and group
RUN groupadd --system appuser \
    && useradd --system --gid appuser --no-create-home appuser

# Copy package metadata and application source, then install dependencies
COPY pyproject.toml ./
COPY src/ ./src/

RUN pip install --no-cache-dir . \
    && chown -R appuser:appuser /app

USER appuser

# Exposes Streamable HTTP MCP endpoint at /mcp and liveness probe at /health
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8000') + '/health', timeout=3)"]

CMD ["python", "-m", "src.server"]
