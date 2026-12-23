FROM node:22-bookworm-slim AS node-runtime

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2 \
    OMP_THREAD_LIMIT=1 \
    NODE_OPTIONS=--max-old-space-size=128 \
    YT_USE_NODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg ca-certificates libstdc++6 libgcc-s1 libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin ytbot

COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY bot.py yt_engine.py /app/
RUN mkdir -p /tmp/yt-playlist-bot-data && chown -R ytbot:ytbot /app /tmp/yt-playlist-bot-data
USER ytbot

EXPOSE 10000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','10000')+'/health',timeout=3)" || exit 1

CMD ["python", "-u", "bot.py"]
