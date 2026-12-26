FROM python:3.13-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.7 /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY src ./src

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

RUN uv sync --frozen --no-dev --no-editable


FROM python:3.13-slim AS runtime

RUN useradd --create-home --shell /usr/sbin/nologin sprsun

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY config ./config

RUN chown -R sprsun:sprsun /app

ENV PATH="/app/.venv/bin:$PATH" \
    TZ=UTC \
    PYTHONUNBUFFERED=1

USER sprsun

ENTRYPOINT ["sprsun"]
CMD ["poll"]
