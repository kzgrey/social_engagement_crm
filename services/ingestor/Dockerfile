FROM python:3.12-slim

WORKDIR /app

COPY packages /app/packages
COPY services/ingestor /app/services/ingestor

RUN pip install --no-cache-dir /app/packages/contracts /app/packages/canonical-model /app/services/ingestor

ENV HOST=0.0.0.0 \
    PORT=8791

EXPOSE 8791

CMD ["python", "-m", "kass_ingestor"]
