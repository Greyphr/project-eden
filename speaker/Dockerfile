# python:3.12-slim -> sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MODEL_DIR=/models
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin speaker
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --timeout 120 --retries 10 -r requirements.txt
# Models are downloaded and checksum-verified NOW, at build time. The running container has no internet.
COPY models.lock.json fetch_models.py ./
RUN python fetch_models.py /models && chmod -R a+rX /models
COPY app.py .
USER 10001
EXPOSE 9000
CMD ["python", "-m", "uvicorn", "app:create_app", "--factory", "--host", "0.0.0.0", "--port", "9000", "--no-server-header"]
