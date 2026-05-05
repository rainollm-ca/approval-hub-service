FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=80 \
    HOST=0.0.0.0 \
    APPROVAL_HUB_STORE=/data/approvals.jsonl \
    APPROVAL_HUB_BASE_URL=https://approvals.rainomotion.com

WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
COPY scripts/approval-hub/approval_hub.py /app/scripts/approval-hub/approval_hub.py
COPY projects/approval-hub-service/approval_hub_service.py /app/projects/approval-hub-service/approval_hub_service.py

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 80

CMD ["python", "/app/projects/approval-hub-service/approval_hub_service.py"]
