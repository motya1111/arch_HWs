FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home app
COPY app app
COPY schemas schemas
COPY migrations migrations
COPY tests tests
COPY scripts scripts
USER app
CMD ["uvicorn","app.producer:app","--host","0.0.0.0","--port","8080"]
