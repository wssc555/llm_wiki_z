# syntax=docker/dockerfile:1

FROM node:22-bookworm-slim AS frontend
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY tsconfig*.json vite.config.ts vite.worker.config.ts index.html components.json ./
COPY src ./src
COPY assets ./assets
COPY scripts ./scripts
RUN npm run build

FROM python:3.12-slim-bookworm AS python-base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates libgomp1 libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 \
    && rm -rf /var/lib/apt/lists/*

FROM python-base AS backend
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY llm_wiki_server ./llm_wiki_server
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev

FROM python-base AS runtime
ENV LLM_WIKI_DATA_DIR=/data/app \
    LLM_WIKI_STATIC_DIR=/app/dist \
    LLM_WIKI_BIND_HOST=127.0.0.1 \
    LLM_WIKI_PORT=19828 \
    LLM_WIKI_NO_BROWSER=1 \
    HOME=/data \
    XDG_CACHE_HOME=/data/cache \
    HF_HOME=/data/cache/huggingface \
    PADDLE_PDX_CACHE_HOME=/data/cache/paddlex
RUN groupadd --gid 10001 wiki \
    && useradd --uid 10001 --gid wiki --home-dir /data --no-create-home wiki \
    && mkdir -p /data/app /data/projects /data/cache \
    && chown -R wiki:wiki /data
COPY --from=backend /app/.venv /app/.venv
COPY --from=backend /app/llm_wiki_server /app/llm_wiki_server
COPY --from=frontend /app/dist /app/dist
COPY --from=frontend /usr/local/bin/node /usr/local/bin/node
COPY --from=frontend /app/dist-worker /app/dist-worker
USER wiki
EXPOSE 19828
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:19828/health', timeout=4).read()"]
ENTRYPOINT ["python", "-m", "llm_wiki_server"]
CMD ["--no-browser"]
