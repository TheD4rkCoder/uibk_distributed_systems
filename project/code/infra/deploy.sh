#!/usr/bin/env bash
# CLARIFICATION: this file was written with an LLM (Claude), structure taken from ex05.
# Starts the VMs (terraform), installs docker + compose on them, copies the code and starts on every VM
# the services of its role (core: monitor + lb, scheduler: db node + scheduler, worker: workers), see compose.aws.yaml.
# Run it again after code changes, it only rebuilds what changed.
#
#   ./deploy.sh                      learner lab key: vockey + ~/Downloads/labsuser.pem
#   KEY_NAME=aws-key KEY=~/.ssh/aws_ed25519.pub ./deploy.sh      own key pair
#   SCHEDULERS=3 WORKER_NODES=2 WORKERS=4 ./deploy.sh            scheduler VMs, worker VMs, worker containers per VM
#   ./deploy.sh test                 runs the tests against the deployed schedulers first (wipes the db!)
#   terraform destroy                when done (lab budget!)
set -euo pipefail

KEY=${KEY:-$HOME/Downloads/labsuser.pem}
KEY_NAME=${KEY_NAME:-vockey}
SCHEDULERS=${SCHEDULERS:-2}
WORKER_NODES=${WORKER_NODES:-1}
WORKERS=${WORKERS:-4}
REMOTE_USER=ec2-user
DIR=$(cd "$(dirname "$0")" && pwd)
CODE=$(dirname "$DIR")
COMPOSE_VERSION=v2.40.3
BUILDX_VERSION=v0.19.3
SSH_OPTIONS="-i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR"

echo "=== terraform ($SCHEDULERS scheduler VMs, $WORKER_NODES worker VMs)"
terraform -chdir="$DIR" init -input=false >/dev/null
terraform -chdir="$DIR" apply -auto-approve -input=false -var "key_name=$KEY_NAME" \
	-var "schedulers=$SCHEDULERS" -var "worker_nodes=$WORKER_NODES" >/dev/null
out() { terraform -chdir="$DIR" output -raw "$1"; }
core=$(out core_public_ip)
core_private=$(out core_private_ip)
read -ra schedulers <<<"$(out scheduler_public_ips)"
read -ra schedulers_private <<<"$(out scheduler_private_ips)"
read -ra workers <<<"$(out worker_public_ips)"
all=("$core" "${schedulers[@]}" "${workers[@]}")

remote()
{
	local ip=$1
	shift
	ssh $SSH_OPTIONS "$REMOTE_USER@$ip" "$@"
}

# docker, compose and the code on one VM
setup()
{
	local ip=$1
	until remote "$ip" true 2>/dev/null; do sleep 3; done
	remote "$ip" 'bash -s' <<SCRIPT
set -e
if ! command -v docker >/dev/null; then
	sudo dnf install -y docker rsync >/dev/null
	sudo systemctl enable --now docker
fi
if [ ! -x /usr/local/lib/docker/cli-plugins/docker-compose ]; then
	sudo mkdir -p /usr/local/lib/docker/cli-plugins
	sudo curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose \
		https://github.com/docker/compose/releases/download/$COMPOSE_VERSION/docker-compose-linux-x86_64
	sudo chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
fi
if [ ! -x /usr/local/lib/docker/cli-plugins/docker-buildx ]; then
	sudo curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-buildx \
		https://github.com/docker/buildx/releases/download/$BUILDX_VERSION/buildx-$BUILDX_VERSION.linux-amd64
	sudo chmod +x /usr/local/lib/docker/cli-plugins/docker-buildx
fi
SCRIPT
	rsync -az --delete --exclude infra --exclude __pycache__ --exclude .pytest_cache --exclude .env \
		-e "ssh $SSH_OPTIONS" "$CODE/" "$REMOTE_USER@$ip:scheduler/"
}

# compose reads .env from the project folder: which files to use and the variables of this VM
write_env()
{
	local ip=$1
	shift
	printf '%s\n' COMPOSE_FILE=compose.yaml:compose.aws.yaml "$@" | remote "$ip" 'cat > scheduler/.env'
}

compose() # ip, compose arguments
{
	local ip=$1
	shift
	remote "$ip" "set -o pipefail; cd scheduler && sudo docker compose $* 2>&1 | tail -3"
}

echo "=== docker + compose + code on ${#all[@]} VMs"
pids=()
for ip in "${all[@]}"; do
	setup "$ip" &
	pids+=($!)
done
for pid in "${pids[@]}"; do wait "$pid"; done

# lb on core: the server-template line (DNS of the local compose setup) becomes one line per scheduler VM
scheduler_urls=()
{
	sed '/server-template/d' "$CODE/lb/haproxy.cfg"
	for i in "${!schedulers_private[@]}"; do
		echo "    server scheduler-$((i + 1)) ${schedulers_private[$i]}:8000"
	done
} | remote "$core" 'cat > scheduler/lb/haproxy.aws.cfg'
for i in "${!schedulers_private[@]}"; do scheduler_urls+=("http://${schedulers_private[$i]}:8000"); done
scheduler_urls_csv=$(IFS=,; echo "${scheduler_urls[*]}")

# every scheduler VM runs one db data node, the schedulers connect to all of them and use the primary
db_hosts=$(IFS=,; echo "${schedulers_private[*]/%/:5432}")
db_url="postgresql://postgres@$db_hosts/scheduler?target_session_attrs=read-write&connect_timeout=2&tcp_user_timeout=3000&keepalives_idle=2&keepalives_interval=1&keepalives_count=2"

write_env "$core" "PRIVATE_IP=$core_private"
for ip in "${workers[@]}"; do write_env "$ip" "SCHEDULER_URLS=$scheduler_urls_csv" "WORKERS=$WORKERS"; done

start_schedulers() # extra variables, e.g. short timeouts for the tests
{
	for i in "${!schedulers[@]}"; do
		write_env "${schedulers[$i]}" "PRIVATE_IP=${schedulers_private[$i]}" "DB_NAME=db$((i + 1))" \
			"MONITOR_HOST=$core_private" "DB_URL=$db_url" "SCHEDULER_ID=scheduler-$((i + 1))" "$@"
	done
	echo "=== db nodes (first one becomes primary, the others copy it)"
	for ip in "${schedulers[@]}"; do compose "$ip" up -d --build --wait --no-deps db1 & done
	wait
	echo "=== schedulers"
	for ip in "${schedulers[@]}"; do compose "$ip" up -d --build --wait --no-deps scheduler & done
	wait
}

if [ "${1:-}" = test ]; then
	echo "=== tests (fresh db, short timeouts, no workers)"
	for ip in "${workers[@]}"; do compose "$ip" down; done
	for ip in "${schedulers[@]}"; do compose "$ip" down -v; done
	compose "$core" --profile test down -v --remove-orphans
	compose "$core" up -d --build --wait --no-deps monitor lb
	start_schedulers LEASE_S=2 LONG_POLL_S=2
	sleep 2 # lb marks the schedulers healthy after its first check
	remote "$core" 'set -o pipefail; cd scheduler && sudo docker compose run --rm --build tests 2>&1 | tail -20'
fi

echo "=== core: monitor + lb"
compose "$core" up -d --build --wait --no-deps monitor lb
start_schedulers
echo "=== workers ($WORKERS per VM)"
for ip in "${workers[@]}"; do compose "$ip" up -d --build --wait --no-deps --remove-orphans worker & done
wait

echo "=== done"
echo "API (lb):   http://$core:8000   (curl http://$core:8000/metrics)"
for i in "${!schedulers[@]}"; do echo "scheduler-$((i + 1)): http://${schedulers[$i]}:8000"; done
echo "db state:   ssh ... $REMOTE_USER@$core 'cd scheduler && sudo docker compose exec monitor pg_autoctl show state'"
echo "ssh:        ssh $SSH_OPTIONS $REMOTE_USER@<ip>   core $core, workers ${workers[*]}"
