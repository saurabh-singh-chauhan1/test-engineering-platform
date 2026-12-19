# Platform image: API and workers (the test sandboxes use sandbox-images/python-runner).
FROM python:3.12-slim

# HTTPS mirrors: some networks block plain-HTTP apt traffic.
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Docker CLI only (static binary): workers start sandbox containers through the host's Docker socket.
ARG DOCKER_CLI_VERSION=27.5.1
RUN curl -fsSL "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz" \
    | tar -xz -C /tmp && mv /tmp/docker/docker /usr/local/bin/docker && rm -rf /tmp/docker

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY sandbox-images ./sandbox-images
RUN uv sync --frozen --no-dev
COPY dashboard/dist ./dashboard/dist

ENV PATH=/app/.venv/bin:$PATH TESTENG_DATA_DIR=/data FASTEMBED_CACHE_PATH=/data/fastembed
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsS http://localhost:8000/health || exit 1
CMD ["testeng", "api", "--host", "0.0.0.0", "--port", "8000"]
