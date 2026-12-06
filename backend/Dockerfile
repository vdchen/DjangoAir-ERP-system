FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=config.settings.dev \
    GUNICORN_WORKERS=2 \
    GUNICORN_THREADS=4

WORKDIR /app

RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system appgroup \
    && useradd --system --gid appgroup --home-dir /app appuser \
    && mkdir -p /app/staticfiles /tmp/prometheus_multiproc /var/lib/celerybeat \
    && chown -R appuser:appgroup /app /tmp/prometheus_multiproc /var/lib/celerybeat

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appgroup . .

USER appuser

# Pre-collect self-hosted Swagger UI sidecar + Django Admin static assets for WhiteNoise
RUN DJANGO_SETTINGS_MODULE=config.settings.base \
    DJANGO_SECRET_KEY=build-time-collectstatic-placeholder-not-used-at-runtime \
    python manage.py collectstatic --noinput

EXPOSE 8000

CMD ["sh", "-c", "exec gunicorn config.wsgi:application --config config/gunicorn_conf.py --bind 0.0.0.0:8000 --worker-class gthread --workers ${GUNICORN_WORKERS:-2} --threads ${GUNICORN_THREADS:-4} --timeout 60 --graceful-timeout 30 --max-requests 1000 --max-requests-jitter 100"]
