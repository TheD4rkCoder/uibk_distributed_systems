#!/bin/sh
# CLARIFICATION: this file was written with an LLM (Claude)
# Fresh stack with short timeouts and without workers (the tests play the worker), then pytest.
set -e
cd "$(dirname "$0")"
docker compose --profile test down -v --remove-orphans
LEASE_S=2 LONG_POLL_S=2 docker compose up -d --build --wait db scheduler
docker compose run --rm --build tests
