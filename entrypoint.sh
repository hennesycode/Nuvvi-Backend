#!/bin/sh
set -e

echo "==> Nuvvi Backend Entrypoint <=="

echo "==> Waiting for database..."
python scripts/wait_for_db.py

if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
    echo "==> Running migrations..."
    python manage.py migrate --noinput
else
    echo "==> Skipping migrations (RUN_MIGRATIONS=false)"
fi

if [ "${RUN_COLLECTSTATIC:-true}" = "true" ]; then
    echo "==> Collecting static files..."
    python manage.py collectstatic --noinput
else
    echo "==> Skipping collectstatic (RUN_COLLECTSTATIC=false)"
fi

if [ "$CREATE_DEFAULT_SUPERUSER" = "true" ]; then
    echo "==> Creating default superuser if needed..."
    python scripts/create_default_superuser.py
else
    echo "==> Skipping default superuser creation"
fi

# Worker/beat pasan su comando (Celery) como argumentos; se ejecuta tal cual.
if [ "$#" -gt 0 ]; then
    echo "==> Starting custom command: $*"
    exec "$@"
fi

echo "==> Starting application..."

if [ "$ENVIRONMENT" = "production" ]; then
    echo "==> Running Daphne ASGI (production, HTTP + WebSocket)"
    exec daphne -b 0.0.0.0 -p 8000 --proxy-headers config.asgi:application
else
    echo "==> Running Django development server (ASGI + WebSocket)"
    exec python manage.py runserver 0.0.0.0:8000
fi
