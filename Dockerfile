FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_HOST=0.0.0.0 APP_PORT=7860 DATABASE_PATH=/app/data/blockradar.db
WORKDIR /app

RUN groupadd --gid 1000 blockradar \
    && useradd --uid 1000 --gid 1000 --create-home blockradar \
    && install -d -m 0750 -o 1000 -g 1000 /app/data

COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

COPY blockradar /app/blockradar
USER 1000:1000
EXPOSE 7860

HEALTHCHECK --start-period=25s --interval=30s --timeout=4s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('APP_PORT', '7860') + '/health', timeout=3).close()"]

CMD ["python", "-m", "blockradar", "serve"]
