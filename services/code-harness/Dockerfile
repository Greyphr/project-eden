FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /srv

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY services/code-harness/main.py /srv/main.py

# OpenCode (the coding CLI the harness drives).
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm ca-certificates git ripgrep && \
    npm install -g opencode-ai && \
    { [ "$(command -v opencode)" = /usr/local/bin/opencode ] || ln -sf "$(command -v opencode)" /usr/local/bin/opencode; } && \
    rm -rf /var/lib/apt/lists/* /root/.npm

ARG CODE_BINARY_URL=""
RUN if [ -n "$CODE_BINARY_URL" ]; then \
      URL="$CODE_BINARY_URL" python -c "import os,urllib.request; urllib.request.urlretrieve(os.environ['URL'], '/usr/local/bin/opencode')" && \
      chmod 0755 /usr/local/bin/opencode; \
    fi

RUN groupadd -g 10001 eden && useradd -u 10001 -g eden -M -d /tmp eden && \
    mkdir -p /workspace && chown -R 10001:10001 /workspace /srv
USER 10001:10001

ENV CODE_WORKSPACE=/workspace CODE_PROXY_URL=http://127.0.0.1:9300/v1
EXPOSE 9300
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "9300"]
