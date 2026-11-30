# CCMS e-filing routing service (Phase C, ML) image.
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY routing_service/ ./routing_service/
# artifacts are committed (small; deterministic deployment) - no training in the image
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1

EXPOSE 8010
CMD ["uvicorn", "routing_service.main:app", "--host", "0.0.0.0", "--port", "8010"]
