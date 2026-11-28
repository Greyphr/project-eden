FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# Non-root user; /data is the only writable place (the named volume). Pin the base image by digest before real use.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin eden \
 && mkdir /data && chown 10001:10001 /data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY eden ./eden
USER 10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "eden.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
