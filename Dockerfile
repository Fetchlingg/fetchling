# Fetchling in one container: the bot, Deno (for YouTube) and the YouTube PO token helper.
# Use it with docker compose, see docs/docker.md.

# Deno, the JavaScript runtime yt-dlp needs for YouTube (official image, binary only).
FROM denoland/deno:bin-2.9.10 AS deno

# The YouTube PO token helper, checked against its published checksum.
FROM debian:trixie-slim AS pot
ARG TARGETARCH
ARG POT_VERSION=v0.8.1
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) arch=x86_64;  sum=e7c264a574fa2705b6e5dc62283a8a4e80130f27b9d7e9df44e6b09aa6151a87 ;; \
      arm64) arch=aarch64; sum=4f4a1f681dba45e695e1c14d314517da180a1fd374afd09d634fd80ef6d0284b ;; \
      *) echo "Unsupported CPU: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /bgutil-pot \
      "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/$POT_VERSION/bgutil-pot-linux-$arch"; \
    echo "$sum  /bgutil-pot" | sha256sum -c -; \
    chmod 0755 /bgutil-pot

FROM python:3.13-slim-trixie

# ffmpeg: merging and converting; 7zip: unzipping .7z and .rar files.
# No aria2c on purpose: it would follow redirects into your local network, which a container can't block
# (the bot's own downloader checks every address).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates ffmpeg 7zip \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin fetchling \
 && install -d -o fetchling -g fetchling -m 0700 /data \
 && install -d -o fetchling -g fetchling /app

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BOT_HOME=/data

USER fetchling
COPY --chown=fetchling:fetchling requirements.txt .
# The bot's own user owns the Python environment, so /update can upgrade yt-dlp in place.
RUN python -m venv .venv \
 && .venv/bin/pip install --no-cache-dir -r requirements.txt

COPY --from=deno --chown=fetchling:fetchling /deno /app/bin/deno
COPY --from=pot --chown=fetchling:fetchling /bgutil-pot /app/bin/bgutil-pot
COPY --chown=fetchling:fetchling . .

VOLUME ["/data"]
ENTRYPOINT ["/app/tools/docker-entrypoint.sh"]
