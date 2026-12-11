FROM python:3.12-slim

WORKDIR /app

COPY packages /app/packages
COPY services/enricher /app/services/enricher
COPY infra/db /app/infra/db

RUN pip install --no-cache-dir /app/packages/contracts /app/packages/canonical-model /app/services/enricher

ENV HOST=0.0.0.0 \
    PORT=8792 \
    OPENAI_MODEL=gpt-4o-mini \
    ENRICH_POLL_INTERVAL_SECONDS=10.0 \
    ENRICH_BATCH_SIZE=25

EXPOSE 8792

CMD ["python", "-m", "kass_enricher"]
