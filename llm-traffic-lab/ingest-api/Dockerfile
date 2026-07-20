# ingest-api/Dockerfile
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends curl gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code \
    && apt-get purge -y curl gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY ingest-api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ingest-api/store.py ingest-api/server.py ingest-api/dedup.py \
     ingest-api/models.py ingest-api/sse_reconstruct.py ingest-api/hashing.py .
COPY attribution/workers/ workers/
COPY attribution/orchestrator/ orchestrator/
CMD ["python", "server.py"]
