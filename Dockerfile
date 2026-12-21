FROM node:22-bookworm-slim AS node-bin

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MALLOC_ARENA_MAX=2 \
    OMP_THREAD_LIMIT=1 \
    NODE_OPTIONS="--max-old-space-size=256" \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg gcc libc6-dev ca-certificates libstdc++6 libgcc-s1 libatomic1 \
    && update-ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 10001 ytbot

COPY --from=node-bin /usr/local/bin/node /usr/local/bin/node

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /app/data && chown -R ytbot:ytbot /app
USER ytbot

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '10000') + '/health', timeout=3)" || exit 1

CMD ["python", "-u", "bot.py"]
