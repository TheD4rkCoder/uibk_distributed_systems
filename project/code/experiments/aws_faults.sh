#!/usr/bin/env bash
# CLARIFICATION: this file was written with an LLM (Claude)
# Fault experiments against the AWS deployment (infra/deploy.sh first). Submits through lb on the core VM
# with experiments/failover.py, injects the fault over ssh after 15 s, then restarts what was killed.
#   kill_scheduler  scheduler container on the VM that does NOT hold the db primary
#   kill_node       scheduler + db container on the VM that holds the db primary (= losing that node)
#   ./experiments/aws_faults.sh [scenario ...]
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p experiments/results
KEY=${KEY:-$HOME/Downloads/labsuser.pem}
SSH="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR"
out() { terraform -chdir=infra output -raw "$1"; }
core=$(out core_public_ip)
read -ra pub <<<"$(out scheduler_public_ips)"
read -ra priv <<<"$(out scheduler_private_ips)"
remote() { local ip=$1; shift; $SSH "ec2-user@$ip" "$@"; }
state() { remote "$core" 'cd scheduler && sudo docker compose exec -T monitor pg_autoctl show state' 2>/dev/null; }

# public IP of the scheduler VM whose db node reports state $1 (primary / secondary)
vm_in()
{
	local host
	host=$(state | awk -F'|' -v s="$1" '$6 ~ " "s" " {split($3, a, ":"); gsub(/ /, "", a[1]); print a[1]}' | head -1)
	for i in "${!priv[@]}"; do
		if [ "${priv[$i]}" = "$host" ]; then echo "${pub[$i]}"; fi
	done
}

wait_healthy()
{
	for _ in $(seq 120); do
		if [ -n "$(vm_in primary)" ] && [ -n "$(vm_in secondary)" ]; then return; fi
		sleep 1
	done
	echo "db cluster not healthy after 120 s" >&2
	state >&2
	exit 1
}

scenarios=("$@")
[ $# -gt 0 ] || scenarios=(kill_scheduler kill_node)
for scenario in "${scenarios[@]}"; do
	wait_healthy
	primary=$(vm_in primary)
	standby=$(vm_in secondary)
	case $scenario in
	kill_scheduler) vm=$standby services="scheduler" ;;
	kill_node) vm=$primary services="scheduler db1" ;;
	*) echo "unknown scenario $scenario" >&2; exit 1 ;;
	esac
	echo "=== $scenario ($services on $vm)"
	python3 experiments/failover.py --api "http://$core:8000" --duration 60 --at 15 --settle 90 \
		--fault "$SSH ec2-user@$vm 'cd scheduler && sudo docker compose kill $services' >/dev/null 2>&1" \
		--out "experiments/results/aws_$scenario.csv"
	# up --no-deps, not start: start checks depends_on, and the monitor runs on another VM
	remote "$vm" "cd scheduler && sudo docker compose up -d --no-deps $services" >/dev/null 2>&1
done
wait_healthy
echo "=== db cluster healthy again"
state
