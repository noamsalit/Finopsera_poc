# Parallel engineer-centric UI. Shares queries.py and the stylesheet with the
# spend UI so the two differ in framing rather than in polish.
FROM python:3.12-slim
WORKDIR /app
COPY ui/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ui/queries.py .
COPY ui/static/ static/
COPY ui-people/app.py .
COPY ui-people/templates/ templates/
CMD ["python", "app.py"]
