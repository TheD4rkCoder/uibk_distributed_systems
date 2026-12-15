-- CLARIFICATION: this file was written with an LLM (Claude)
-- Applied by every scheduler at startup (idempotent, under an advisory lock), so it lands on whichever node is primary.
-- The database is the source of truth: everything else (queue messages, worker progress) can be rebuilt or is retried.

CREATE TABLE IF NOT EXISTS workflows (
    id         BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- definition of a job, never changes after submit (except the cancelled flag)
CREATE TABLE IF NOT EXISTS jobs (
    id              BIGSERIAL PRIMARY KEY,
    type            TEXT NOT NULL,
    payload         JSONB NOT NULL DEFAULT '{}',
    cron            TEXT,                          -- recurring job if set
    max_attempts    INT NOT NULL DEFAULT 3,
    backoff_s       DOUBLE PRECISION NOT NULL DEFAULT 1,
    timeout_s       DOUBLE PRECISION NOT NULL DEFAULT 60,
    idempotency_key TEXT UNIQUE,                   -- same key twice -> same job
    workflow_id     BIGINT REFERENCES workflows(id),
    depends_on      BIGINT[] NOT NULL DEFAULT '{}',-- job ids of the same workflow
    cancelled       BOOLEAN NOT NULL DEFAULT false,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- one row per execution slot: a one-shot job has one run, a recurring job one per cron time
CREATE TABLE IF NOT EXISTS runs (
    id               BIGSERIAL PRIMARY KEY,
    job_id           BIGINT NOT NULL REFERENCES jobs(id),
    state            TEXT NOT NULL,                -- WAITING SCHEDULED DISPATCHED RUNNING SUCCEEDED FAILED CANCELLED
    slot_at          TIMESTAMPTZ NOT NULL,         -- planned time, stays the same across retries
    due_at           TIMESTAMPTZ NOT NULL,         -- when the next attempt is due (slot_at + backoff on retries)
    attempt          INT NOT NULL DEFAULT 1,
    fence            INT NOT NULL DEFAULT 0,       -- +1 on every claim and expiry, old fences are rejected
    worker_id        TEXT,
    scheduler_id     TEXT,
    dispatched_at    TIMESTAMPTZ,
    lease_until      TIMESTAMPTZ,
    cancel_requested BOOLEAN NOT NULL DEFAULT false,
    result           JSONB,
    error            TEXT,
    UNIQUE (job_id, slot_at)                       -- a recurring slot can only be created once
);

-- the index the schedulers poll: only SCHEDULED runs, ordered by due time
CREATE INDEX IF NOT EXISTS runs_due ON runs (due_at) WHERE state = 'SCHEDULED';
CREATE INDEX IF NOT EXISTS runs_job ON runs (job_id);

-- append-only history, written in the same transaction as every state change
CREATE TABLE IF NOT EXISTS run_events (
    id        BIGSERIAL PRIMARY KEY,
    run_id    BIGINT NOT NULL REFERENCES runs(id),
    at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    old_state TEXT,
    new_state TEXT NOT NULL,
    actor     TEXT NOT NULL,                       -- client, scheduler id or worker id
    fence     INT NOT NULL,
    info      TEXT
);
CREATE INDEX IF NOT EXISTS run_events_run ON run_events (run_id);
