#!/usr/bin/env bash
# CLARIFICATION: this file was written with an LLM (Claude)
# Database fault scenarios against the local compose stack (docker compose up -d first). For each: wait until
# the cluster is healthy (one primary, one secondary), run experiments/failover.py with the fault, heal it.
#   ./experiments/db_faults.sh [scenario ...]     scenarios: kill_standby kill_primary partition_primary pause_primary
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p experiments/results
NET=$(docker network ls --format '{{.Name}}' | grep -m1 "^$(basename "$PWD")_default$")

state() { docker compose exec -T monitor pg_autoctl show state 2>/dev/null; }
node_in() { state | awk -F'|' -v s="$1" '$6 ~ " "s" " {gsub(/ /, "", $1); print $1}' | head -1; }  # node reporting state $1

wait_healthy()
{
	for _ in $(seq 120); do
		if [ -n "$(node_in primary)" ] && [ -n "$(node_in secondary)" ]; then return; fi
		sleep 1
	done
	echo "cluster not healthy after 120 s" >&2
	state >&2
	exit 1
}

run() # name, fault command, heal command
{
	echo "=== $1"
	wait_healthy
	python3 experiments/failover.py --duration 60 --at 15 --fault "$2" --out "experiments/results/$1.csv"
	eval "$3"
	sleep 2
}

for s in "${@:-kill_standby kill_primary partition_primary pause_primary}"; do
	for scenario in $s; do
		wait_healthy
		primary_svc=$(node_in primary)  # reconnecting after a partition needs the DNS alias again
		primary=code-$primary_svc-1
		standby=code-$(node_in secondary)-1
		case $scenario in
		kill_standby) run "$scenario" "docker kill $standby" "docker start $standby >/dev/null" ;;
		kill_primary) run "$scenario" "docker kill $primary" "docker start $primary >/dev/null" ;;
		partition_primary) run "$scenario" "docker network disconnect $NET $primary" "docker network connect --alias $primary_svc $NET $primary" ;;
		pause_primary) run "$scenario" "docker pause $primary; (sleep 30; docker unpause $primary) &" "true" ;;
		*) echo "unknown scenario $scenario" >&2; exit 1 ;;
		esac
	done
done
wait_healthy
echo "=== cluster healthy again"
state
