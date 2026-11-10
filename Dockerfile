# FinanceTracker Docker image (single user, data on the /data volume)

FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATABASE=/data/finance.db \
    DATA_DIR=/data \
    SECRET_KEY_FILE=/data/secret_key \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 \
    PATH="/app/.venv/bin:$PATH"

# Non-root user
RUN groupadd -r financetracker && useradd -r -g financetracker financetracker

WORKDIR /app

# Runtime dependencies from uv.lock into /app/.venv, on the image's Python
# (.python-version is left out: it pins the local dev interpreter).
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups

COPY app.py sync_connectors.py ./
COPY templates/ templates/
COPY static/ static/

RUN mkdir -p /data && chown -R financetracker:financetracker /data /app
USER financetracker

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4", "app:app"]
