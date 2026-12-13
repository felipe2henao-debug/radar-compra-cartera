FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RADAR_DB_PATH=/app/data/tasas_sfc.duckdb \
    PORT=8000

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY app ./app
COPY data/tasas_sfc.duckdb ./data/tasas_sfc.duckdb

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir ".[mcp,agents,web]"

RUN useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
