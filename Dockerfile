FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install . \
 && useradd --uid 1000 --create-home ghost \
 && mkdir -p /data /config \
 && chown ghost:ghost /data

USER ghost
ENV TG_SESSION=/data/ghost \
    GHOST_CONFIG=/config/config.yaml \
    GHOST_HEALTH_FILE=/tmp/ghost.health
VOLUME ["/data"]

# Healthy while the bot completes a Telegram API round-trip at least every ~2 minutes.
# (Podman keeps HEALTHCHECK only when building with --format docker.)
HEALTHCHECK --interval=60s --timeout=10s --start-period=180s --retries=3 \
  CMD python -c "import os,sys,time; p=os.environ['GHOST_HEALTH_FILE']; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p) < 120 else 1)"

ENTRYPOINT ["ghost"]
CMD ["run"]
