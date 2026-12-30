#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
# Each run owns its network and volumes. Both startups share that project.
project="ttm-smoke-$(cat /proc/sys/kernel/random/uuid)"
compose=(docker compose --env-file /dev/null -p "$project" -f compose.smoke.yml)
log=$(mktemp)

cleanup() {
    rm -f -- "$log"
    "${compose[@]}" down -v --remove-orphans --rmi local
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

"${compose[@]}" build bot
"${compose[@]}" up -d postgres redis

# Feed the check through stdin so the image contains only the application.
for run in 1 2; do
    echo "Startup $run on the same database"
    if ! timeout -k 5 100 "${compose[@]}" run --rm -T bot ./docker-entrypoint.sh python - "$run" \
        < scripts/check-startup.py > "$log" 2>&1; then
        tail -n 60 "$log" >&2
        exit 1
    fi
    grep -Fx 'Startup checks passed' "$log"
done

timeout -k 5 60 "${compose[@]}" run --rm -T bot python - < scripts/check-registration.py
timeout -k 5 60 "${compose[@]}" run --rm -T bot python - < scripts/check-completion.py
timeout -k 5 60 "${compose[@]}" run --rm -T bot python - < scripts/check-creation.py

# Exercise the image CMD without overriding the entrypoint or contacting Telegram.
"${compose[@]}" create bot
container=$("${compose[@]}" ps -aq bot)
docker cp scripts/check-polling.py "$container:/app/sitecustomize.py"
if ! timeout -k 5 100 docker start -a "$container" > "$log" 2>&1 \
    || [[ $(docker inspect -f '{{.State.ExitCode}}' "$container") != 0 ]] \
    || [[ $(grep -Fxc 'Polling reached' "$log") != 1 ]]; then
    tail -n 60 "$log" >&2
    exit 1
fi
echo "Polling reached once"

timeout -k 5 30 "${compose[@]}" run --rm -T bot python - < scripts/check-postgres.py

# Require the expected failure before migrations. The outer timeout guards Docker itself.
expect_failure() {
    local expected_status=$1 message=$2 override=$3 status=0
    timeout --preserve-status -k 5 35 "${compose[@]}" run --rm -T \
        -e SERVICE_WAIT_SECONDS=8 -e "$override" bot > "$log" 2>&1 || status=$?
    cat "$log"
    if [[ $status != "$expected_status" ]] || ! grep -Fq "$message" "$log" \
        || grep -Fq 'Applying migrations...' "$log"; then
        echo "Expected exit $expected_status before migrations with '$message'" >&2
        exit 1
    fi
}

# Closed ports simulate unavailable services without stopping the shared stack.
expect_failure 124 'Timed out waiting for PostgreSQL after 8s' POSTGRES_PORT=1
expect_failure 124 'Timed out waiting for Redis after 8s' REDIS_PORT=1

pg_error='PostgreSQL connection failed: check database, user and password'
expect_failure 1 "$pg_error" POSTGRES_PASSWORD=wrong
expect_failure 1 "$pg_error" POSTGRES_DB=missing
expect_failure 1 'Redis authentication failed' REDIS_PASSWORD=wrong

for port in POSTGRES_PORT REDIS_PORT; do
    expect_failure 1 "Input should be greater than or equal to 1" "$port=0"
    expect_failure 1 "Input should be greater than or equal to 1" "$port=-1"
    expect_failure 1 'Input should be less than or equal to 65535' "$port=65536"
done
