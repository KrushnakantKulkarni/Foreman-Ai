FROM python:3.11-slim

WORKDIR /app

COPY pyproject.toml uv.lock* ./

RUN pip install --no-cache-dir uv && \
    uv sync --frozen --no-dev

COPY app/ ./app/

# ADD THESE TWO LINES:
COPY alembic/ ./alembic/
COPY alembic.ini ./alembic.ini

RUN useradd --create-home --shell /bin/bash appuser && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

CMD ["uv", "run", "uvicorn", "app.main:application", "--host", "0.0.0.0", "--port", "8000"]
