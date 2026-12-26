# The translator's image, apart from the web app's so that one carries no models. Build it from the
# repo root (it needs pnit.py and commands/ too):
#   docker build -f translator/Dockerfile -t pnit-translator .
# Give it PNIT_APP_DATABASE_URL, and a volume for the downloaded models:
#   docker run -v pnit-argos:/home/appuser/.local/share/argos-translate -e PNIT_APP_DATABASE_URL=... pnit-translator --forever

# Stage 1: resolve dependencies from translator/uv.lock (Argos Translate, CPU torch, psycopg)
FROM python:3.13-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
WORKDIR /app/translator
COPY translator/pyproject.toml translator/uv.lock ./
COPY entities /app/entities
RUN uv sync --frozen --no-install-project --extra postgres --python /usr/local/bin/python3

# Stage 2: runtime
FROM python:3.13-slim
WORKDIR /app
RUN useradd --create-home --shell /bin/sh appuser
COPY --from=builder /app/translator/.venv translator/.venv
COPY pnit.py ./
COPY commands commands
COPY pnitlib pnitlib
COPY translator/translator translator/translator
COPY entities entities
ENV PATH=/app/translator/.venv/bin:$PATH PYTHONPATH=/app/translator
USER appuser
ENTRYPOINT ["python", "-m", "translator"]
