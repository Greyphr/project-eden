# Eden Authenticator - Serial key validation service
# Build: docker build -t eden-authenticator -f services/authenticator/Dockerfile .
# Run: docker run -p 8788:8788 -v eden_auth_data:/data eden-authenticator

FROM python:3.12-slim AS base

# Disable FastAPI telemetry BEFORE any Python imports
ENV FASTAPI_DISABLE_TELEMETRY=1

# Install runtime dependencies only
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN groupadd -g 10001 eden && useradd -u 10001 -g eden -m -s /bin/bash eden

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY eden/ ./eden/
COPY services/authenticator/ ./services/authenticator/

# Create data directory
RUN mkdir -p /data && chown -R eden:eden /data /app

USER eden

ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

EXPOSE 8788

HEALTHCHECK --interval=15s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8788/api/auth/health', timeout=3)"

CMD ["python", "-m", "eden.authenticator"]