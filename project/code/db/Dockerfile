# CLARIFICATION: this file was written with an LLM (Claude)
# Postgres 17 + pg_auto_failover: the same image runs the monitor and the data nodes (see run.sh)
FROM postgres:17
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-17-auto-failover \
    && rm -rf /var/lib/apt/lists/*
# a new standby copies the primary with pg_basebackup, which first waits for a (spread) checkpoint:
# with the default 5 min interval that alone took ~95 s, with these settings ~15 s at most
RUN sed -i -e "s/^#checkpoint_timeout = .*/checkpoint_timeout = 30s/" \
           -e "s/^#checkpoint_completion_target = .*/checkpoint_completion_target = 0.5/" \
           /usr/share/postgresql/17/postgresql.conf.sample \
    && grep -E "^checkpoint_(timeout|completion_target)" /usr/share/postgresql/17/postgresql.conf.sample
# pg_autoctl keeps its config and state next to the data (one volume), so a recreated container resumes
ENV PGDATA=/var/lib/postgresql/data/pgdata \
    XDG_CONFIG_HOME=/var/lib/postgresql/data/config \
    XDG_DATA_HOME=/var/lib/postgresql/data/share
COPY run.sh /usr/local/bin/run.sh
USER postgres
ENTRYPOINT ["/usr/local/bin/run.sh"]
