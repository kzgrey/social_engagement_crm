FROM python:3.12-slim

WORKDIR /app

COPY packages/contracts /app/packages/contracts
COPY services/viewer /app/services/viewer

RUN pip install --no-cache-dir /app/packages/contracts /app/services/viewer

ENV HOST=0.0.0.0 \
    PORT=8794

EXPOSE 8794

CMD ["python", "-m", "kass_viewer"]
