FROM python:3.12-slim

WORKDIR /app

COPY packages /app/packages
COPY services/enricher /app/services/enricher

RUN pip install --no-cache-dir /app/packages/contracts /app/packages/canonical-model /app/services/enricher

ENV HOST=0.0.0.0 \
    PORT=8792

EXPOSE 8792

CMD ["python", "-m", "kass_enricher"]
