#!/bin/sh
# CLARIFICATION: this file was written with an LLM (Claude)
# Fresh stack with short timeouts and without workers (the tests play the worker), then pytest.
# The tests go through lb, so consecutive calls land on different schedulers (SCHEDULERS, default 3).
set -e
cd "$(dirname "$0")"
docker compose --profile test down -v --remove-orphans
LEASE_S=2 LONG_POLL_S=2 docker compose up -d --build --wait monitor db1 db2 scheduler lb
sleep 2  # lb marks the schedulers healthy after its first check
docker compose run --rm --build tests
