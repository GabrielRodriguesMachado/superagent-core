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
ARG TARGETARCH
RUN set -eu; \
    case "$TARGETARCH" in \
        amd64) sum=9bca2d1c16825f109907a23307628a2f0698fbf99662b73a5cf0b020293072b8 ;; \
        arm64) sum=b57e8063f18862647c9d22727c32e9da1b963f8bf9db648fe123a6975695640f ;; \
        *) exit 1 ;; \
    esac; \
    release="gh_2.101.0_linux_$TARGETARCH"; \
    python -c 'import sys; from urllib.request import urlretrieve; urlretrieve(sys.argv[1], "gh.tar.gz")' \
        "https://github.com/cli/cli/releases/download/v2.101.0/$release.tar.gz"; \
    printf '%s  gh.tar.gz\n' "$sum" | sha256sum --check; \
    tar -xzf gh.tar.gz -C /usr/local/bin --strip-components=2 "$release/bin/gh"; \
    rm gh.tar.gz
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
COPY docs/configuracao.md docs/comandos.md docs/funcionalidades.md ./docs/
COPY docs/areas/publicacao-e-entrega.md ./docs/areas/
COPY web/src/App.tsx ./web/src/
COPY config.example.toml README.md ./
COPY Dockerfile .bb-env-teardown.sh ./
COPY .github/workflows/pytest-subprocess.yml ./.github/workflows/
CMD ["uv", "run", "--frozen", "--all-groups", "python", "-m", "pytest", "-q"]
