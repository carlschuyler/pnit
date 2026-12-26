#!/usr/bin/env bash
# Run the backend tests: pnit's (tests/, system Python, stdlib only), the enricher's
# (enricher/tests, through uv for spaCy) and the translator's (translator/tests: stdlib, Argos
# faked). The Postgres ones skip here: ./test-postgres.sh runs them.
set -euo pipefail
cd "$(dirname "$0")"
python3 -m unittest discover tests
(cd enricher && uv run python -m unittest discover -s tests)
python3 -m unittest discover -s translator/tests
