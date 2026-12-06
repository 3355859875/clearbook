FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /uvx /bin/

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY web ./web
COPY skills ./skills

RUN uv sync --locked --no-dev

VOLUME ["/app/data"]
EXPOSE 8420

CMD ["uv", "run", "--no-dev", "clearbook", "--db", "/app/data/clearbook.db", "serve", "--host", "0.0.0.0", "--port", "8420"]
