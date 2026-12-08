#!/usr/bin/env bash
# CLARIFICATION: this file was written with an LLM (Claude), structure taken from ex05.
# Starts the VM (terraform), installs docker + compose on it, copies the code and runs the stack.
# Run it again after code changes, it only rebuilds what changed.
#
#   ./deploy.sh                      learner lab key: vockey + ~/Downloads/labsuser.pem
#   KEY_NAME=aws-key KEY=~/.ssh/aws_ed25519.pub ./deploy.sh      own key pair
#   ./deploy.sh test                 also runs the tests on the VM
#   terraform destroy                when done (lab budget!)
set -euo pipefail

KEY=${KEY:-$HOME/Downloads/labsuser.pem}
KEY_NAME=${KEY_NAME:-vockey}
REMOTE_USER=ec2-user
DIR=$(cd "$(dirname "$0")" && pwd)
CODE=$(dirname "$DIR")
COMPOSE_VERSION=v2.40.3
BUILDX_VERSION=v0.19.3
SSH_OPTIONS="-i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR"

echo "=== terraform"
terraform -chdir="$DIR" init -input=false >/dev/null
terraform -chdir="$DIR" apply -auto-approve -input=false -var "key_name=$KEY_NAME" >/dev/null
ip=$(terraform -chdir="$DIR" output -raw node_public_ip)

remote()
{
	ssh $SSH_OPTIONS "$REMOTE_USER@$ip" "$@"
}

echo "=== waiting for SSH on $ip"
until remote true 2>/dev/null; do sleep 3; done

echo "=== docker + compose"
remote 'bash -s' <<SCRIPT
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

echo "=== copying the code"
rsync -az --delete --exclude infra --exclude __pycache__ --exclude .pytest_cache \
	-e "ssh $SSH_OPTIONS" "$CODE/" "$REMOTE_USER@$ip:scheduler/"

if [ "${1:-}" = test ]; then
	echo "=== tests"
	remote 'cd scheduler && sudo ./run_tests.sh 2>&1 | tail -20'
fi

echo "=== starting the stack"
remote 'cd scheduler && sudo docker compose up -d --build --wait --remove-orphans 2>&1 | tail -3'

echo "=== done: API at http://$ip:8000 (curl http://$ip:8000/metrics), ssh $SSH_OPTIONS $REMOTE_USER@$ip"
