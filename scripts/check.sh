#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
export UV_NO_ENV_FILE=1

uv sync --locked --python 3.13

checks_status=0
uv run --no-sync ruff check . || checks_status=1
uv run --no-sync ruff format --check . || checks_status=1
uv run --no-sync python -m pytest || checks_status=1

if [[ -n ${MYPY_REPORT:-} ]]; then
    report=$MYPY_REPORT
else
    report=$(mktemp)
    trap 'rm -- "$report"' EXIT
fi

mypy_status=0
uv run --no-sync python -m mypy --no-color-output > "$report" 2>&1 || mypy_status=$?
cat -- "$report"

case $mypy_status in
    0) ;;
    1)
        if grep -Eq '^Found [0-9]+ errors? in [0-9]+ files? \(checked [0-9]+ source files?\)$' "$report"; then
            printf '%s\n' 'Mypy reported type errors. Review the report for the current typing debt.'
        else
            printf '%s\n' 'Mypy exited before producing a complete type-check report.' >&2
            exit 1
        fi
        ;;
    *)
        printf 'Mypy failed with exit code %s.\n' "$mypy_status" >&2
        exit "$mypy_status"
        ;;
esac

exit "$checks_status"
