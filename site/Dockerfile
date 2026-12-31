# syntax=docker/dockerfile:1
# WolfePack Public Website — Multi-stage zero-dependency Python 3.13 container
# Compiles docs/wiki/* + docs/wiki/assets/* at build time so the runtime container
# is 100% self-contained with zero runtime repository or external CDN dependencies.

FROM python:3.13-slim AS builder

ARG SITE_BASE_URL=https://wolfepack.dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SITE_BASE_URL=${SITE_BASE_URL}

WORKDIR /src

COPY docs/wiki /src/docs/wiki
COPY site/build.py /src/site/build.py
COPY site/ticker-baseline.json /src/site/ticker-baseline.json
COPY site/concepts /src/site/concepts
COPY site/content /src/site/content
COPY site/static /src/site/static
COPY site/server.py /src/site/server.py
COPY site/copy_editor.py /src/site/copy_editor.py

RUN python /src/site/build.py \
      --wiki-dir /src/docs/wiki \
      --static-dir /src/site/static \
      --concepts-dir /src/site/concepts \
      --content-dir /src/site/content \
      --out-dir /src/site/dist \
      --base-url "${SITE_BASE_URL}"

FROM python:3.13-slim AS runtime

ARG SITE_BASE_URL=https://wolfepack.dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    SITE_BASE_URL=${SITE_BASE_URL} \
    SITE_DIST_DIR=/app/site/dist \
    WAITLIST_DB_PATH=/app/data/waitlist.db

RUN groupadd --system wolfepack \
    && useradd --system --gid wolfepack --home-dir /app --shell /usr/sbin/nologin wolfepack \
    && mkdir -p /app/site /app/data \
    && chown -R wolfepack:wolfepack /app

WORKDIR /app

COPY --from=builder --chown=wolfepack:wolfepack /src/site/server.py /app/site/server.py
COPY --from=builder --chown=wolfepack:wolfepack /src/site/copy_editor.py /app/site/copy_editor.py
COPY --from=builder --chown=wolfepack:wolfepack /src/site/dist /app/site/dist

USER wolfepack

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"]

CMD ["python", "/app/site/server.py"]
