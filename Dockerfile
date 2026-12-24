FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_SYSTEM_PYTHON=1

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /usr/local/bin/

WORKDIR /app

# Dependencies first: this slow layer is reused until they change.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY . /app
RUN uv sync --locked --no-dev

ENV PATH="/app/.venv/bin:${PATH}"

# The application files stay owned by root; only the data directories are writable.
RUN mkdir -p /app/data /app/backups \
    && chown 1000:1000 /app/data /app/backups

USER 1000:1000

EXPOSE 8080

CMD ["uvicorn", "spectra.web.server:app", "--host", "0.0.0.0", "--port", "8080", "--log-level", "warning"]
