FROM node:22.19.0-bookworm-slim AS bb-build
ARG BB_APP_VERSION=0.50.1
RUN npm install -g "bb-app@${BB_APP_VERSION}"

FROM python:3.12-slim-bookworm AS core-deps
WORKDIR /app
RUN pip install --no-cache-dir uv==0.12.19
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache

FROM core-deps AS app-deps
RUN uv sync --frozen --no-dev --group router --no-cache

FROM node:24-bookworm-slim AS web-build
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web ./
RUN npm run build

FROM python:3.12-slim-bookworm AS runtime
WORKDIR /app
COPY --from=bb-build /usr/local/bin/node /usr/local/bin/node
COPY --from=bb-build /usr/local/lib/node_modules/bb-app /usr/local/lib/node_modules/bb-app
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 libatomic1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ENV BB_DATA_DIR=/var/lib/superagent/bb
RUN mkdir -p "$BB_DATA_DIR" \
    && for executable in bb bb-app bb-server bb-host-daemon; do \
        ln -s "../lib/node_modules/bb-app/dist/$executable.js" "/usr/local/bin/$executable"; \
    done
COPY superagent ./superagent
COPY --from=web-build /web/dist /app/web
ENV SUPERAGENT_WEB_DIR=/app/web
ENTRYPOINT ["/app/.venv/bin/python", "-m", "superagent.cli"]
CMD ["--help"]

FROM runtime AS app-core
LABEL io.superagent.project=superagent-core
COPY --from=core-deps /app/.venv /app/.venv

FROM runtime AS app
LABEL io.superagent.project=superagent-core
COPY --from=app-deps /app/.venv /app/.venv

FROM python:3.12-slim-bookworm AS tests
LABEL io.superagent.project=superagent-core
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN pip install --no-cache-dir uv==0.12.19
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --all-groups --no-cache
COPY superagent ./superagent
COPY tests ./tests
COPY deploy ./deploy
COPY evals ./evals
COPY docs/configuracao.md docs/comandos.md ./docs/
COPY docs/areas/publicacao-e-entrega.md ./docs/areas/
COPY config.example.toml README.md ./
COPY Dockerfile .bb-env-teardown.sh ./
COPY .github/workflows/pytest-subprocess.yml ./.github/workflows/
CMD ["uv", "run", "--frozen", "--all-groups", "python", "-m", "pytest", "-q"]
