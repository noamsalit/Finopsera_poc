# ui/Dockerfile -- Finops UI. Needs the claude CLI for the chat page.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code \
    && apt-get purge -y curl gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY ui/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ui/app.py ui/queries.py .
COPY ui/templates/ templates/
COPY ui/static/ static/
CMD ["python", "app.py"]
