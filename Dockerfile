FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# идентификатор сборки для cache-busting (?v= в index.html, const BUILD в app.js):
#   docker build --build-arg BUILD=$(git rev-parse --short HEAD) .
# не задан — приложение выведет его из mtime файлов шелла при старте
ARG BUILD
ENV BUILD=${BUILD}

ENV DATA_DIR=/data \
    PORT=8080

EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT}"]
