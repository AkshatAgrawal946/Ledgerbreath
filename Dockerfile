FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    DATA_DIR=/data \
    PORT=3000

WORKDIR /app

# Layer-cache Python dependencies before copying source
COPY requirements-web.txt .
RUN pip install --no-cache-dir -r requirements-web.txt

# Non-root user and persistent data directory
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data

COPY --chown=appuser:appuser src/ ./src/
COPY --chown=appuser:appuser web/ ./web/
COPY --chown=appuser:appuser config.json ./config.json

USER appuser

EXPOSE 3000

CMD ["sh", "-c", "uvicorn web.server:app --host 0.0.0.0 --port ${PORT:-3000}"]
