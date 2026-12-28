#!/bin/sh
set -eu

export PATH="/.venv/bin:$PATH"

wait_seconds=${SERVICE_WAIT_SECONDS:-30}
case "$wait_seconds" in
    *[!0-9]*|0*) echo "SERVICE_WAIT_SECONDS must be a positive integer" >&2; exit 2 ;;
esac

for service in PostgreSQL Redis; do
    echo "Waiting for $service..."
    timeout -k 2 "$wait_seconds" python -m app.core.wait_for_service "$service" || {
        status=$?
        if [ "$status" -eq 124 ]; then
            echo "Timed out waiting for $service after ${wait_seconds}s" >&2
        fi
        exit "$status"
    }
done

echo "Applying migrations..."
python -m alembic upgrade head

# The smoke test supplies a command to run after migrations without polling.
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

echo "Starting bot..."
exec python -m app.main
