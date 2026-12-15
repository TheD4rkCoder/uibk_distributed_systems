#!/bin/sh
# CLARIFICATION: this file was written with an LLM (Claude)
# run.sh monitor | node
# "create" on an existing node (volume from an earlier run) just runs it again.
# PGDATA and the pg_autoctl config/state paths are set in the Dockerfile.
#
# Failover timing (defaults of pg_auto_failover: ~55 s from a crashed primary to a new one, measured):
#   the monitor marks a node unhealthy after UNHEALTHY_MS without health check and report, then waits
#   DEMOTE_TIMEOUT_MS before promoting the standby. That wait is the split-brain protection: a primary that
#   reaches neither the monitor nor its standby demotes itself after PARTITION_S, so DEMOTE_TIMEOUT_MS must
#   stay longer than PARTITION_S, otherwise an isolated old primary could still accept writes.
set -e
: "${PG_HOSTNAME:?name or IP under which the other nodes reach this one}"
# pid files of the previous run survive a container restart in /tmp: after a crash (docker kill) they say
# "pg_autoctl is already running with pid 1", which is us again. Only this one pg_autoctl runs in the container.
rm -rf /tmp/pg_autoctl
UNHEALTHY_MS=${UNHEALTHY_MS:-4000}
DEMOTE_TIMEOUT_MS=${DEMOTE_TIMEOUT_MS:-8000}
PARTITION_S=${PARTITION_S:-5}

case "$1" in
monitor)
	# the monitor's settings are Postgres settings of its pgautofailover extension: set once it accepts connections
	(
		until psql -q -d pg_auto_failover -c "SELECT 1" >/dev/null 2>&1; do sleep 1; done
		psql -q -d pg_auto_failover <<-SQL
			ALTER SYSTEM SET pgautofailover.health_check_period = 1000;
			ALTER SYSTEM SET pgautofailover.health_check_timeout = 1000;
			ALTER SYSTEM SET pgautofailover.health_check_retry_delay = 500;
			ALTER SYSTEM SET pgautofailover.node_considered_unhealthy_timeout = $UNHEALTHY_MS;
			ALTER SYSTEM SET pgautofailover.primary_demote_timeout = $DEMOTE_TIMEOUT_MS;
			SELECT pg_reload_conf();
		SQL
		echo "run.sh: monitor timeouts set (unhealthy ${UNHEALTHY_MS} ms, demote ${DEMOTE_TIMEOUT_MS} ms)"
	) &
	exec pg_autoctl create monitor --ssl-self-signed --auth trust --hostname "$PG_HOSTNAME" --run
	;;
node)
	set -- --ssl-self-signed --auth trust --pg-hba-lan \
		--hostname "$PG_HOSTNAME" --name "${PG_NAME:-$PG_HOSTNAME}" --dbname scheduler \
		--monitor "postgresql://autoctl_node@${MONITOR_HOST:?}/pg_auto_failover?sslmode=require"
	if [ ! -f "$PGDATA/postmaster.opts" ] && [ ! -d "$XDG_CONFIG_HOME/pg_autoctl" ]; then
		pg_autoctl create postgres "$@"  # first start: register and create the config, then set our timeout
	fi
	pg_autoctl config set timeout.network_partition_timeout "$PARTITION_S" >/dev/null
	exec pg_autoctl create postgres "$@" --run
	;;
*)
	echo "usage: run.sh monitor | node" >&2
	exit 1
	;;
esac
