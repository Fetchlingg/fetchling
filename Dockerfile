# Fetchling in Docker. Easiest: docker compose up -d --build (see README.md).
FROM denoland/deno:bin-2.9.7 AS deno

FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 \
    BOT_HOME=/data PATH=/app/.venv/bin:$PATH
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg aria2 procps ca-certificates \
 && rm -rf /var/lib/apt/lists/*
# yt-dlp needs a JavaScript runtime for YouTube
COPY --from=deno /deno /usr/local/bin/deno
RUN deno --version
WORKDIR /app
COPY requirements.txt .
RUN python -m venv .venv && .venv/bin/pip install -U pip && .venv/bin/pip install -r requirements.txt
COPY bot ./bot
COPY tools ./tools
COPY cookies/README.txt ./cookies/README.txt
COPY ytdlp.json.example .env.example ./
# run as an unprivileged user; /data holds the database, Telegram session, cookies and downloads
RUN useradd --create-home --uid 1000 fetchling && mkdir -p /data /app/bin \
 && chown -R fetchling: /data /app/bin /app/.venv
USER fetchling
VOLUME ["/data"]
CMD ["python", "-m", "bot"]
