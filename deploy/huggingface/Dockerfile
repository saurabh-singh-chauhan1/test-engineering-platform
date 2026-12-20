# Hugging Face Spaces image (Docker SDK): API + dashboard on port 7860, as the user Spaces require (uid 1000).
# Spaces have no Docker daemon, Postgres or Redis: runs use the local sandbox, SQLite and the in-process queue.
# Demo runs are made at build time, so the dashboard has data from the first visit (and again after a restart).

FROM node:24-slim AS dashboard
WORKDIR /build/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/ ./
RUN npm run build

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 user
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

USER user
ENV HOME=/home/user PATH=/home/user/app/.venv/bin:$PATH UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 \
    PYTHONUNBUFFERED=1 TESTENG_DATA_DIR=/home/user/app/data TESTENG_RAG=bm25
WORKDIR /home/user/app

COPY --chown=user pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY --chown=user src ./src
RUN uv sync --frozen --no-dev
COPY --chown=user samples ./samples
COPY --chown=user --from=dashboard /build/dashboard/dist ./dashboard/dist

# The samples are folders, not git checkouts; make them repos so run metadata (commit, recent changes) works.
RUN git config --global user.email demo@example.invalid && git config --global user.name demo \
    && for d in samples/*/; do git -C "$d" init -q && git -C "$d" add -A && git -C "$d" commit -qm sample; done \
    && testeng demo

COPY --chown=user deploy/huggingface/start.sh ./start.sh
EXPOSE 7860
CMD ["sh", "start.sh"]
