FROM python:3.12-slim-bookworm AS app-core
LABEL io.superagent.project=superagent-core
WORKDIR /app
COPY --from=node:22.19.0-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22.19.0-bookworm-slim /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 libatomic1 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install -g bb-app@0.49.0 \
    && npm cache clean --force
ENV BB_DATA_DIR=/var/lib/superagent/bb
RUN mkdir -p "$BB_DATA_DIR" && pip install --no-cache-dir uv==0.12.19
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache
COPY superagent ./superagent
ENTRYPOINT ["/app/.venv/bin/python", "-m", "superagent.cli"]
CMD ["--help"]

FROM app-core AS app
LABEL io.superagent.project=superagent-core
RUN uv sync --frozen --no-dev --group router --no-cache

FROM python:3.12-slim-bookworm AS tests
LABEL io.superagent.project=superagent-core
WORKDIR /app
RUN pip install --no-cache-dir uv==0.12.19
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --all-groups --no-cache
COPY superagent ./superagent
COPY tests ./tests
COPY evals ./evals
COPY config.example.toml ./
COPY Dockerfile .bb-env-teardown.sh ./
CMD ["uv", "run", "--frozen", "--all-groups", "python", "-m", "pytest", "-q"]
