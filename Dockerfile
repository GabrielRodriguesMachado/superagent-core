FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir uv==0.12.19
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-cache
COPY superagent ./superagent
COPY tests ./tests
CMD ["uv", "run", "--frozen", "--no-sync", "python", "-m", "pytest", "-q"]
