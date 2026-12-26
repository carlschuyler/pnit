#!/usr/bin/env bash
# Run every test: the backend (./test-backend.sh), the frontend (./test-frontend.sh), Postgres
# (./test-postgres.sh, in Docker) and the browser smoke test on this checkout (./smoke-local.sh, in
# Docker, without the internet). One failing doesn't stop the others; a summary at the end, and exit
# status 1 if any failed. Arguments pick the parts to run (backend, frontend, postgres, smoke), e.g.
# `./test-everything.sh smoke`; none: all of them. Without pnit.db the smoke test is skipped; run
# smoke-test.py itself to test a deployed site.
set -uo pipefail
cd "$(dirname "$0")" || exit

results=()
run() {  # run NAME COMMAND...: record PASS or FAIL
    local name="$1"; shift
    echo "=== $name"
    if "$@"; then results+=("PASS  $name"); else results+=("FAIL  $name"); fi
}

smoke() {
    if [ -f pnit.db ]; then
        run smoke ./smoke-local.sh
    else
        results+=("SKIP  smoke (no pnit.db to copy)")
    fi
}

parts=("$@")
[ ${#parts[@]} -gt 0 ] || parts=(backend frontend postgres smoke)
for part in "${parts[@]}"; do
    case "$part" in
        backend) run backend ./test-backend.sh ;;
        frontend) run frontend ./test-frontend.sh ;;
        postgres) run postgres ./test-postgres.sh ;;
        smoke) smoke ;;
        *) echo "Unknown part: $part (backend, frontend, postgres or smoke)" >&2; exit 2 ;;
    esac
done

echo "=== summary"
printf '%s\n' "${results[@]}"
! printf '%s\n' "${results[@]}" | grep -q '^FAIL'
