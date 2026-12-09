FROM python:3.12-slim

WORKDIR /app

COPY packages /app/packages
COPY services/collector/automation /app/services/collector/automation

RUN pip install --no-cache-dir /app/packages/contracts /app/packages/canonical-model /app/services/collector/automation

CMD ["python", "-m", "kass_collector_automation"]
