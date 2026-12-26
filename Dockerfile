# One image per role, CPU only. Each target holds the packages of its own
# dependency group (pyproject.toml) and nothing of the other roles:
#
#   docker build .                   backend: sme-chatbot-api, port 8000
#   docker build --target gradio .   Gradio frontend, port 7860
#   docker build --target ingest .   sme-ingest-docsvc and sme-ingest-s3
#
# All three run as uid 1000 and need nothing writable but /tmp, plus /app/data
# for the backend and the ingestor: `--read-only --cap-drop ALL` works.

# ---- base: what the three images have in common ------------------------------
FROM python:3.14-slim AS base

# Nothing installs packages in a finished image: no pip, nor ensurepip, which
# would bring it back. No setuid or setgid programs either (su, mount, passwd, ...).
#
# uid/gid 1000 is fixed so that the host's ./data can be chowned to match, see
# docs/procedures/docker-deployment.md "Step 1". The user owns /app/data only: it
# can't change the code it runs.
RUN pip uninstall --yes --quiet --root-user-action=ignore pip \
    && rm -r /usr/local/lib/python3.*/ensurepip \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --create-home --shell /usr/sbin/nologin app \
    && install -d /app \
    && install -d -o app -g app /app/data

WORKDIR /app
ENV PATH="/app/.venv/bin:${PATH}"

# ---- builders: none of these stages ships ------------------------------------
FROM python:3.14-slim AS builder

# Install uv from its official distroless image, pinned (tag + digest) to the
# same version CI and the release workflow use (UV_VERSION in
# .github/workflows/ci-chatbot.yml) - bump all three together.
COPY --from=ghcr.io/astral-sh/uv:0.11.26@sha256:3d868e555f8f1dbc324afa005066cd11e1053fc4743b9808ca8025283e65efa5 /uv /usr/local/bin/uv

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./

# The embedding model (~480 MB). Only the files that decide what is downloaded are
# copied, so other source changes reuse this stage. HF_TOKEN is only needed if
# Hugging Face asks for one, for example over its rate limit; it stays in this stage.
FROM builder AS model
RUN uv sync --frozen --no-default-groups --group retrieval --no-install-project
COPY src/sme_chatbot/__init__.py src/sme_chatbot/config.py src/sme_chatbot/index_params.py \
     src/sme_chatbot/fetch_model.py src/sme_chatbot/
# hadolint ignore=DL3064
ARG HF_TOKEN=""
# Fixed dates, /app included, so that the same model gives the same layer in every
# build: a host that upgrades doesn't download it again.
RUN HF_TOKEN="${HF_TOKEN}" PYTHONPATH=src .venv/bin/python -m sme_chatbot.fetch_model \
        --directory /out/app/models/embedding \
    && find /out -exec touch --date=@0 {} +

# Packages first (cached across source-only changes), then the project itself.
FROM builder AS build-backend
RUN uv sync --frozen --no-default-groups --group backend --no-install-project
COPY src/ src/
RUN uv sync --frozen --no-default-groups --group backend \
    && .venv/bin/python -m compileall -q src

FROM builder AS build-ingest
RUN uv sync --frozen --no-default-groups --group ingest --no-install-project
COPY src/ src/
RUN uv sync --frozen --no-default-groups --group ingest \
    && .venv/bin/python -m compileall -q src

# The frontend imports nothing from sme_chatbot: packages only.
FROM builder AS build-gradio
RUN uv sync --frozen --no-default-groups --group frontend --no-install-project

# ---- gradio ------------------------------------------------------------------
FROM base AS gradio

COPY --from=build-gradio /app/.venv .venv
COPY frontends/gradio_app.py frontends/

# Every interface of the container, or a published port would not reach it.
ENV GRADIO_SERVER_NAME=0.0.0.0 \
    GRADIO_SERVER_PORT=7860

# Numeric (= the app user) so orchestrators can verify runAsNonRoot.
USER 1000:1000

EXPOSE 7860

# python, not curl: the slim base image ships no curl. GET / answers even while the
# backend is down, and with a login set, when GET /config answers 401.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:7860/', timeout=4)"]

CMD ["python", "frontends/gradio_app.py"]

# ---- with-model: base of the backend and the ingestor, which share its layers --
FROM base AS with-model

# The whole tree: a copy into /app/models would record today's date for /app.
COPY --from=model /out /

# EMBEDDING_MODEL_DIR: outside /app/data, which a volume hides.
# HF_HUB_OFFLINE: nothing is downloaded at run time. A RERANKER_MODEL has to be a
# local directory (docs/procedures/docker-deployment.md).
ENV EMBEDDING_MODEL_DIR=/app/models/embedding \
    HF_HUB_OFFLINE=1

# ---- ingest ------------------------------------------------------------------
FROM with-model AS ingest

# antiword: extracts the text of legacy .doc files.
# Version pinned to python:3.14-slim's current trixie candidate - bump
# deliberately (`apt-cache policy antiword` inside the base image) rather
# than letting it float.
RUN apt-get update \
    && apt-get install -y --no-install-recommends antiword=0.37-17 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build-ingest /app/.venv .venv
COPY --from=build-ingest /app/src src

USER 1000:1000

CMD ["sme-ingest-docsvc"]

# ---- backend: last, so it is what a build without --target gives ---------------
FROM with-model AS backend

COPY --from=build-backend /app/.venv .venv
COPY --from=build-backend /app/src src

# Set by the release workflow's `docker build --build-arg` (the release tag);
# defaults to "dev" for local/manual builds. Surfaced at GET /health and in
# the OpenAPI info.version — read via config.APP_VERSION.
ARG APP_VERSION=dev
ENV APP_VERSION="${APP_VERSION}"

# Listen on every interface of the container: on the default, loopback, neither a
# published port nor a Kubernetes probe would reach the API.
ENV API_HOST=0.0.0.0

USER 1000:1000

EXPOSE 8000

# /health is unauthenticated in every AUTH_MODE (see api/main.py).
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=4)"]

CMD ["sme-chatbot-api"]
