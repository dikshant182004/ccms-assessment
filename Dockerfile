# CCMS backend + scheduler image (also serves the deterministic routing rules,
# because the ingestor imports routing_service.respondent_rules).
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# backend + shared routing rules + data (CSV backfill/reconciliation source)
COPY backend/ ./backend/
COPY routing_service/ ./routing_service/
COPY code/ ./code/
COPY data/ ./data/
COPY scripts/ ./scripts/

ENV PYTHONPATH=/app/backend:/app \
    PYTHONUNBUFFERED=1

WORKDIR /app/backend
EXPOSE 8000

# default: run migrations then serve; the scheduler overrides the command
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
