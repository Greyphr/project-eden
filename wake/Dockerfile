# syntax=docker/dockerfile:1
# python:3.12-slim -> sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MODEL_DIR=/models WAKE_MODEL=/models/hey_jarvis.onnx \
    PIP_DEFAULT_TIMEOUT=15 PIP_RETRIES=50
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin wake
WORKDIR /app
COPY requirements-service.txt .
COPY wheelhouse/ /wheels/
# A local wheelhouse avoids slow/flaky downloads on this PC; pip still falls back to the index for a clean checkout.
RUN --mount=type=cache,target=/root/.cache/pip \
    if ls /wheels/*.whl >/dev/null 2>&1; then \
      pip install --no-index --find-links /wheels --timeout 15 --retries 50 -r requirements-service.txt; \
    else \
      pip install --find-links /wheels --timeout 15 --retries 50 -r requirements-service.txt; \
    fi
# openWakeWord's Linux metadata pulls tflite-runtime (no Python 3.12 wheel). We use ONNX only,
# so install the package without that unused dependency; every module it imports is pinned above.
RUN --mount=type=cache,target=/root/.cache/pip \
    if ls /wheels/*.whl >/dev/null 2>&1; then \
      pip install --no-index --find-links /wheels --timeout 15 --retries 50 --no-deps openwakeword==0.6.0; \
    else \
      pip install --find-links /wheels --timeout 15 --retries 50 --no-deps openwakeword==0.6.0; \
    fi
# Models are downloaded and checksum-verified NOW, at build time. The running container has no internet.
COPY models.lock.json fetch_models.py ./
RUN python fetch_models.py /models && chmod -R a+rX /models
COPY wake_core.py service.py ./
USER 10001
EXPOSE 9100
CMD ["python", "-m", "uvicorn", "service:create_app", "--factory", "--host", "0.0.0.0", "--port", "9100", "--no-server-header"]
