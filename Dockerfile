# Subscription bot + dashboard in one container.
#   docker build -t sub-bot .
#   docker run -d --name sub-bot --env-file .env -p 5000:5000 -v sub_bot_data:/data sub-bot
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    PORT=5000

WORKDIR /app

# run as a normal user, never as root
RUN useradd --create-home --uid 10001 appuser \
 && mkdir -p /data \
 && chown appuser:appuser /data

COPY requirements.txt .
RUN pip install -r requirements.txt

# .dockerignore keeps .env, the Google key file, local databases and tests OUT of the image
COPY --chown=appuser:appuser . .

USER appuser

# everything that must survive a restart (the database, uploads, the login-cookie key) lives here
VOLUME ["/data"]
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','5000'), timeout=4)"

CMD ["python", "docker/start.py"]
