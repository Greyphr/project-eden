# python:3.12-slim -> sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# The host updater passes the checked-out release tag; a plain local build keeps the source default.
ARG EDEN_VERSION=0.1.0
ENV EDEN_VERSION=${EDEN_VERSION}
# Non-root user; /data is the only writable place (the named volume).
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin eden \
 && mkdir /data && chown 10001:10001 /data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY eden ./eden
USER 10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "eden.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
