# python:3.12-slim -> sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /srv

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# OpenCode (the coding CLI the harness drives). Pin the version and prove that
# the flag we rely on exists, so a future CLI change fails the build instead of
# breaking code runs at runtime.
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm ca-certificates git ripgrep && \
    rm -rf /var/lib/apt/lists/*

RUN npm install -g opencode-ai@1.19.6 \
      --fetch-retries=10 \
      --fetch-retry-mintimeout=20000 \
      --fetch-retry-maxtimeout=120000 \
      --fetch-timeout=600000 && \
    { [ "$(command -v opencode)" = /usr/local/bin/opencode ] || ln -sf "$(command -v opencode)" /usr/local/bin/opencode; } && \
    opencode run --help 2>&1 | grep -q -- '--auto' && \
    rm -rf /root/.npm

ARG CODE_BINARY_URL=""
ARG CODE_BINARY_SHA256=""
RUN set -eu; \
    if [ -n "$CODE_BINARY_URL" ]; then \
      if [ -z "$CODE_BINARY_SHA256" ]; then \
        echo "CODE_BINARY_SHA256 is required when CODE_BINARY_URL is set" >&2; \
        exit 1; \
      fi; \
      URL="$CODE_BINARY_URL" SHA="$CODE_BINARY_SHA256" python -c "import hashlib, os, urllib.request; data = urllib.request.urlopen(os.environ['URL']).read(); actual = hashlib.sha256(data).hexdigest(); assert actual == os.environ['SHA'].lower(), 'CODE_BINARY_SHA256 mismatch'; open('/usr/local/bin/opencode', 'wb').write(data)"; \
      chmod 0755 /usr/local/bin/opencode; \
    fi

# App code last so editing it never re-runs the slow CLI install above.
COPY services/code-harness/main.py /srv/main.py
COPY services/code-harness/proxy.py /srv/proxy.py

RUN groupadd -g 10001 eden && useradd -u 10001 -g eden -M -d /home/eden eden && \
    mkdir -p /home/eden /workspace && chown -R 10001:10001 /home/eden /workspace /srv
USER 10001:10001

# Disk-backed agent home (mounted as a volume) so sessions/snapshots never fill the RAM tmpfs.
ENV HOME=/home/eden \
    XDG_CONFIG_HOME=/home/eden/.config \
    XDG_DATA_HOME=/home/eden/.local/share \
    XDG_CACHE_HOME=/home/eden/.cache \
    CODE_WORKSPACE=/workspace \
    CODE_PROXY_BASE=http://code:9300/v1
EXPOSE 9300
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "9300"]
