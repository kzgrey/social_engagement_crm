FROM python:3.12-slim

WORKDIR /app

COPY packages /app/packages
COPY services/ingestor /app/services/ingestor
COPY infra/db /app/infra/db

RUN pip install --no-cache-dir /app/packages/contracts /app/packages/canonical-model /app/services/ingestor

ENV HOST=0.0.0.0 \
    PORT=8791 \
    RAW_CAPTURE_DIR=/data \
    INGEST_POLL_INTERVAL_SECONDS=5.0

EXPOSE 8791

CMD ["python", "-m", "kass_ingestor"]
