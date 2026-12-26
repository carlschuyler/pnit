# Stage 1: resolve dependencies from uv.lock (psycopg for Postgres)
FROM python:3.13-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --extra postgres --python /usr/local/bin/python3

# Stage 2: runtime
FROM python:3.13-slim
WORKDIR /app

# Version string passed from deploy script
ARG PNIT_VERSION=dev
ENV PNIT_VERSION=${PNIT_VERSION}

RUN useradd --create-home --shell /bin/sh appuser
COPY --from=builder /app/.venv .venv
COPY pnit.py feeds.txt rules.txt ./
COPY commands commands
COPY pnitlib pnitlib
# ui/dist/: the pages' scripts, built beforehand into build/ui-dist/ (npm run build),
# apart from the ui/dist/ that run-dev.sh's watcher keeps (.dockerignore leaves that out)
COPY ui ui
COPY build/ui-dist ui/dist
RUN test -f ui/dist/meta.json || { echo "build/ui-dist/ isn't built: run npm run build first" >&2; exit 1; }
RUN chown appuser /app
ENV PATH=/app/.venv/bin:$PATH
USER appuser
EXPOSE 8000
# Web service by default; run `python pnit.py fetch` from the same image for the fetch job.
CMD ["sh", "-c", "exec python pnit.py serve --host 0.0.0.0 --port ${PORT:-8000}"]
