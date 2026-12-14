FROM ghcr.io/astral-sh/uv:0.11.6-python3.13-trixie@sha256:b3c543b6c4f23a5f2df22866bd7857e5d304b67a564f4feab6ac22044dde719b AS uv_source
FROM python:3.11-slim AS runtime
COPY --from=uv_source /usr/local/bin/uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends libodbc2 libseccomp2 && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10000 harness \
    && install -d -m 0700 -o harness -g harness /run/harness-transform
WORKDIR /opt/harness
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --extra harness --extra data --extra feishu --no-install-project \
    && .venv/bin/python -I -B -c "from importlib.metadata import version; from lark_oapi.ws import Client; assert version('lark-oapi') == '1.5.3'"
COPY src ./src
COPY environments/benchmarks/harness_product ./environments/benchmarks/harness_product
COPY packaging/release/candidate-version.txt ./packaging/release/candidate-version.txt
ARG DARA_EVAL_REVISION
RUN if [ -n "$DARA_EVAL_REVISION" ]; then printf '%s\n' "$DARA_EVAL_REVISION" | grep -Exq '[0-9a-f]{40}' && printf '%s\n' "$DARA_EVAL_REVISION" > benchmark-revision.txt; fi
COPY agent ./agent
COPY tools ./tools
COPY daclaw_constants.py ./
ENV PYTHONPATH=/opt/harness/src:/opt/harness PYTHONUNBUFFERED=1
USER harness
ENTRYPOINT ["/opt/harness/.venv/bin/python", "-m"]

FROM docker:29.1.3-cli@sha256:4fa0ee1f3a7e4354c4ea34558b6d4ee32859baf4973d4c8ccc8e7fe3dd730c04 AS docker_cli

FROM runtime AS parser-control
USER root
COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker

FROM node:22-bookworm-slim AS frontend
WORKDIR /work
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build:harness

FROM nginx:1.28-alpine AS ingress
COPY docker/harness/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=frontend /work/dist/harness/ /usr/share/nginx/html/
