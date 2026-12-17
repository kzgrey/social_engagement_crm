FROM python:3.12-slim

WORKDIR /app

COPY packages /app/packages
COPY services/publisher /app/services/publisher
COPY infra/db /app/infra/db

RUN pip install --no-cache-dir /app/packages/contracts /app/packages/canonical-model /app/services/publisher

ENV HOST=0.0.0.0 \
    PORT=8793

EXPOSE 8793

CMD ["python", "-m", "kass_publisher"]
