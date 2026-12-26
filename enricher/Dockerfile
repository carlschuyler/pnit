# The enricher's image, apart from the web app's so that one carries no spaCy. Build it from
# the repo root (it needs pnit.py and commands/ too):
#   docker build -f enricher/Dockerfile -t pnit-enricher .
# Give it PNIT_FETCH_DATABASE_URL, and a volume at /data for the names tables (and dumps):
#   docker run -v pnit-names:/data -e PNIT_FETCH_DATABASE_URL=... pnit-enricher --build-names   # once
#   docker run -v pnit-names:/data -e PNIT_FETCH_DATABASE_URL=... pnit-enricher

# Stage 1: resolve dependencies from enricher/uv.lock (spaCy, its model, psycopg for Postgres)
FROM python:3.13-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
WORKDIR /app/enricher
COPY enricher/pyproject.toml enricher/uv.lock ./
COPY entities /app/entities
RUN uv sync --frozen --no-install-project --extra postgres --python /usr/local/bin/python3

# Stage 2: runtime
FROM python:3.13-slim
WORKDIR /app
RUN useradd --create-home --shell /bin/sh appuser && mkdir /data && chown appuser /data
COPY --from=builder /app/enricher/.venv enricher/.venv
COPY pnit.py ./
COPY commands commands
COPY pnitlib pnitlib
COPY enricher/enricher enricher/enricher
COPY entities entities
ENV PATH=/app/enricher/.venv/bin:$PATH PYTHONPATH=/app/enricher PNIT_NAMES_DIR=/data/names PNIT_DUMPS_DIR=/data/dumps
VOLUME /data
USER appuser
ENTRYPOINT ["python", "-m", "enricher"]
