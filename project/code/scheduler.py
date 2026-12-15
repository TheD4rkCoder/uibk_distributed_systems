# CLARIFICATION: this file was written with an LLM (Claude)
"""Scheduler node, approach A (time-index polling).

One process does two things:
- HTTP API (FastAPI) for clients (submit, cancel, query) and for workers (next, heartbeat, complete)
- a background loop that polls Postgres for due runs and keeps them in an in-memory ready list

Workers long-poll POST /next: the scheduler takes a run from its ready list and hands it out.
A scheduler only takes as many due runs as workers are waiting on it, so with several schedulers a run is never
parked at a scheduler that no worker is asking (it stays SCHEDULED for a scheduler that has a waiting worker).
Approach B (timer wheel, MS4) only replaces fetch_due(): the wheel fills the same ready list.

All state changes are conditional UPDATEs (WHERE state = ... AND fence = ...), so several schedulers
can run at the same time without applying the same transition twice. Postgres' now() is the only clock.

Postgres is replicated (pg_auto_failover, primary + synchronous standby). DB_URL lists every node with
target_session_attrs=read-write, so new connections always go to the current primary; connections to a
failed primary are dropped by the pool's check and replaced.
"""

import os
import queue
import re
import socket
import struct
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime

import anyio
from croniter import croniter
from fastapi import FastAPI, HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import psycopg_pool.base
from psycopg_pool import ConnectionPool
from pydantic import BaseModel


def skip_name(buf, i):
    """Index after a DNS name at buf[i] (labels, ending in a 0 byte or a compression pointer)."""
    while buf[i] and buf[i] < 0xC0:
        i += 1 + buf[i]
    return i + (2 if buf[i] >= 0xC0 else 1)


def compose_name():
    """Name of this replica as compose numbers it (scheduler-1, scheduler-2, ...), else the hostname.
    The hostname of a compose replica is its container id, but Docker's DNS (127.0.0.11) answers a reverse
    lookup of the container's IP with <project>-scheduler-<n>.<network>. Asked directly over UDP, because
    gethostbyaddr would read /etc/hosts first and return the container id again."""
    try:
        ip = socket.gethostbyname(socket.gethostname())
        qname = b"".join(bytes([len(p)]) + p.encode() for p in [*reversed(ip.split(".")), "in-addr", "arpa"]) + b"\0"
        query = struct.pack(">6H", 0x5c5c, 0x0100, 1, 0, 0, 0) + qname + struct.pack(">2H", 12, 1)  # PTR, IN
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(1)
            sock.sendto(query, ("127.0.0.11", 53))
            resp = sock.recv(512)
        if struct.unpack(">H", resp[6:8])[0] == 0:
            return socket.gethostname()  # no answer: not in compose
        i = skip_name(resp, 12 + len(qname) + 4) + 10  # header, question, answer name, type/class/ttl/length
        label = resp[i + 1:i + 1 + resp[i]].decode()  # first label of the PTR target, e.g. code-scheduler-2
        m = re.search(r"(scheduler-\d+)$", label)
        return m.group(1) if m else socket.gethostname()
    except (OSError, IndexError, struct.error, UnicodeDecodeError):
        return socket.gethostname()


DB_URL = os.environ.get(
    "DB_URL", "postgresql://postgres@db1:5432,db2:5432/scheduler?target_session_attrs=read-write&connect_timeout=2&tcp_user_timeout=3000&keepalives_idle=2&keepalives_interval=1&keepalives_count=2")
SCHEDULER_ID = os.environ.get("SCHEDULER_ID") or compose_name()  # AWS sets it explicitly
POLL_S = float(os.environ.get("POLL_S", "0.5"))  # poll interval, bounds the scheduling precision
LEASE_S = float(os.environ.get("LEASE_S", "10"))  # a worker must heartbeat within this time
CLAIM_TIMEOUT_S = float(os.environ.get("CLAIM_TIMEOUT_S", "30"))  # DISPATCHED but never handed out -> SCHEDULED again
LONG_POLL_S = float(os.environ.get("LONG_POLL_S", "20"))  # how long /next waits for work before answering "empty"
READY_MAX = int(os.environ.get("READY_MAX", "100"))  # max runs in the ready list (backpressure)

# While the primary is down, the pool reconnects with exponential backoff (1, 2, 4, 8, ... s): after a 55 s
# failover the next attempt only came at ~63 s. A constant 0.5 s finds the new primary right after promotion.
psycopg_pool.base.AttemptWithBackoff.INITIAL_DELAY = 0.5
psycopg_pool.base.AttemptWithBackoff.DELAY_BACKOFF = 1.0
# check: test a connection before handing it out, so connections to a failed primary are not reused
# timeout: a request fails after 5 s without a connection instead of hanging (default 30 s)
# max_size: connections stuck on an unreachable old primary do not block new ones to the new primary
# (DB_URL also sets tcp_user_timeout / keepalives, so a connection without answers fails after ~3 s)
pool = ConnectionPool(DB_URL, kwargs={"row_factory": dict_row}, open=False, check=ConnectionPool.check_connection,
                      timeout=5, min_size=4, max_size=20)
ready = queue.Queue()  # runs this scheduler has marked DISPATCHED, waiting for a worker
waiting = 0  # /next calls currently waiting on this scheduler = how many runs it may take
waiting_lock = threading.Lock()
worker_arrived = threading.Event()  # set by /next, wakes dispatch_loop early while there is a backlog


def log_event(cur, run_id, old, new, actor, fence, info=None):
    cur.execute(
        "INSERT INTO run_events (run_id, old_state, new_state, actor, fence, info) VALUES (%s, %s, %s, %s, %s, %s)",
        (run_id, old, new, actor, fence, info),
    )


def next_cron(cron, after):
    return croniter(cron, after).get_next(datetime)


def retry_or_fail(cur, run, actor, error):
    """Called when an attempt did not succeed (error or expired lease). run must be locked.
    Retry with backoff if attempts are left, otherwise FAILED. fence + 1, so the old worker is locked out."""
    if run["cancel_requested"]:
        new = "CANCELLED"
        cur.execute("UPDATE runs SET state = 'CANCELLED', fence = fence + 1, error = %s WHERE id = %s", (error, run["id"]))
    elif run["attempt"] < run["max_attempts"]:
        new = "SCHEDULED"
        backoff = run["backoff_s"] * 2 ** (run["attempt"] - 1)  # 1x, 2x, 4x, ...
        cur.execute(
            """UPDATE runs SET state = 'SCHEDULED', attempt = attempt + 1, fence = fence + 1,
                   due_at = now() + make_interval(secs => %s), worker_id = NULL, lease_until = NULL, error = %s
               WHERE id = %s""",
            (backoff, error, run["id"]),
        )
    else:
        new = "FAILED"
        cur.execute("UPDATE runs SET state = 'FAILED', fence = fence + 1, error = %s WHERE id = %s", (error, run["id"]))
    log_event(cur, run["id"], "RUNNING", new, actor, run["fence"] + 1, error)


# ---------- background loop ----------

def fetch_due():
    """Approach A: find due runs in the time index, mark them DISPATCHED and put them into the ready list.
    SKIP LOCKED lets several schedulers poll the same index without blocking each other.
    Returns True if more runs may be due than were taken (backlog), see dispatch_loop."""
    room = min(READY_MAX, waiting) - ready.qsize()
    if room <= 0:
        return True  # no idle worker here: runs stay SCHEDULED for another scheduler, overload shows up as lateness
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE runs r SET state = 'DISPATCHED', dispatched_at = now(), scheduler_id = %s
               FROM jobs j
               WHERE j.id = r.job_id AND r.id IN (
                   SELECT id FROM runs WHERE state = 'SCHEDULED' AND due_at <= now()
                   ORDER BY due_at LIMIT %s FOR UPDATE SKIP LOCKED)
               RETURNING r.id AS run_id, r.job_id, r.attempt, r.fence, r.slot_at, r.due_at, r.dispatched_at,
                         j.type, j.payload, j.timeout_s, j.cron, j.cancelled""",
            (SCHEDULER_ID, room),
        )
        runs = cur.fetchall()
        for r in runs:
            log_event(cur, r["run_id"], "SCHEDULED", "DISPATCHED", SCHEDULER_ID, r["fence"])
            if r["cron"] and not r["cancelled"]:
                # recurring job: the next slot is created now, the unique (job_id, slot_at) blocks duplicates
                nxt = next_cron(r["cron"], r["slot_at"])
                cur.execute(
                    """INSERT INTO runs (job_id, state, slot_at, due_at) VALUES (%s, 'SCHEDULED', %s, %s)
                       ON CONFLICT (job_id, slot_at) DO NOTHING RETURNING id""",
                    (r["job_id"], nxt, nxt),
                )
                new = cur.fetchone()
                if new:
                    log_event(cur, new["id"], None, "SCHEDULED", SCHEDULER_ID, 0, "next cron slot")
    # only after the commit, a worker must not get a run that is not DISPATCHED yet
    for r in runs:
        ready.put(r)
    return len(runs) == room


def release_surplus():
    """More runs in the ready list than workers waiting (a worker gave up its long poll or died after the run
    was fetched for it): give the surplus back right away instead of after CLAIM_TIMEOUT_S, so another
    scheduler with a waiting worker can take it. The conditional UPDATE skips runs handed out in the meantime."""
    surplus = []
    while ready.qsize() > waiting:
        try:
            surplus.append(ready.get_nowait())
        except queue.Empty:
            break
    if not surplus:
        return
    with pool.connection() as conn, conn.cursor() as cur:
        for r in surplus:
            cur.execute(
                """UPDATE runs SET state = 'SCHEDULED'
                   WHERE id = %s AND state = 'DISPATCHED' AND attempt = %s AND scheduler_id = %s
                   RETURNING fence""",
                (r["run_id"], r["attempt"], SCHEDULER_ID),
            )
            row = cur.fetchone()
            if row:
                log_event(cur, r["run_id"], "DISPATCHED", "SCHEDULED", SCHEDULER_ID, row["fence"], "no worker waiting")


def expire_leases():
    """RUNNING without heartbeat until lease_until: the worker is dead or stalled -> retry or FAILED."""
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT r.id, r.attempt, r.fence, r.cancel_requested, j.max_attempts, j.backoff_s
               FROM runs r JOIN jobs j ON j.id = r.job_id
               WHERE r.state = 'RUNNING' AND r.lease_until < now()
               FOR UPDATE OF r SKIP LOCKED"""
        )
        for run in cur.fetchall():
            retry_or_fail(cur, run, SCHEDULER_ID, "lease expired")


def redispatch_unclaimed():
    """DISPATCHED for too long: the scheduler holding it crashed (its ready list is gone) -> SCHEDULED again."""
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE runs SET state = 'SCHEDULED'
               WHERE state = 'DISPATCHED' AND dispatched_at < now() - make_interval(secs => %s)
               RETURNING id, fence""",
            (CLAIM_TIMEOUT_S,),
        )
        for r in cur.fetchall():
            log_event(cur, r["id"], "DISPATCHED", "SCHEDULED", SCHEDULER_ID, r["fence"], "claim timeout")


def update_workflows():
    """WAITING steps: start them once all dependencies SUCCEEDED, cancel them once one FAILED or was CANCELLED.
    Done here instead of in /complete, so two steps finishing at the same time need no extra locking.
    A chain a -> b -> c is cancelled one step per loop."""
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE runs r SET state = 'SCHEDULED', due_at = now()
               FROM jobs j
               WHERE r.job_id = j.id AND r.state = 'WAITING'
                 AND NOT EXISTS (SELECT 1 FROM runs d WHERE d.job_id = ANY(j.depends_on) AND d.state <> 'SUCCEEDED')
               RETURNING r.id, r.fence"""
        )
        for r in cur.fetchall():
            log_event(cur, r["id"], "WAITING", "SCHEDULED", SCHEDULER_ID, r["fence"], "dependencies succeeded")
        cur.execute(
            """UPDATE runs r SET state = 'CANCELLED'
               FROM jobs j
               WHERE r.job_id = j.id AND r.state = 'WAITING'
                 AND EXISTS (SELECT 1 FROM runs d WHERE d.job_id = ANY(j.depends_on) AND d.state IN ('FAILED', 'CANCELLED'))
               RETURNING r.id, r.fence"""
        )
        for r in cur.fetchall():
            log_event(cur, r["id"], "WAITING", "CANCELLED", SCHEDULER_ID, r["fence"], "dependency did not succeed")


def dispatch_loop():
    """Fills the ready list: every POLL_S, and under a backlog also as soon as a worker arrives at /next.
    A fetch takes at most one run per waiting worker, so with only the poll interval a worker could get
    at most one run per POLL_S (2 workers: ~4 runs/s, measured lateness grew to 40 s at 10 jobs/s).
    Waking on arrival only while there is a backlog keeps the database load at one query per POLL_S when
    nothing is due, and at about one query per hand-out under load."""
    while True:
        try:
            release_surplus()
            backlog = fetch_due()
        except Exception as e:  # database down: keep trying, nothing is lost
            print(f"[{SCHEDULER_ID}] dispatch failed: {e}", flush=True)
            backlog = False
        if backlog:
            worker_arrived.wait(POLL_S)
            worker_arrived.clear()
        else:
            time.sleep(POLL_S)


def scheduler_loop():
    """Housekeeping: expired leases, unclaimed runs of crashed schedulers, workflow steps."""
    while True:
        try:
            expire_leases()
            redispatch_unclaimed()
            update_workflows()
        except Exception as e:  # database down: keep trying, nothing is lost
            print(f"[{SCHEDULER_ID}] poll failed: {e}", flush=True)
        time.sleep(POLL_S)


def apply_schema():
    """Every scheduler applies the (idempotent) schema at startup; the advisory lock keeps two schedulers
    from creating the same table at the same time."""
    with open(os.path.join(os.path.dirname(__file__), "schema.sql")) as f:
        sql = f.read()
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(1)")
        conn.execute(sql)


@asynccontextmanager
async def lifespan(app):
    # every waiting /next call holds a thread, the default limit of 40 would cap the number of workers
    anyio.to_thread.current_default_thread_limiter().total_tokens = 500
    pool.open(wait=True, timeout=120)  # the primary may still be starting up
    apply_schema()
    threading.Thread(target=dispatch_loop, daemon=True).start()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    yield
    pool.close()


app = FastAPI(lifespan=lifespan)


# ---------- client API ----------

class JobIn(BaseModel):
    type: str
    payload: dict = {}
    run_at: datetime | None = None  # one-shot delayed job (default: now)
    cron: str | None = None  # recurring job, 5 fields, or 6 with seconds at the end
    max_attempts: int = 3
    backoff_s: float = 1.0
    timeout_s: float = 60.0
    idempotency_key: str | None = None


class StepIn(JobIn):
    name: str
    depends_on: list[str] = []


class WorkflowIn(BaseModel):
    steps: list[StepIn]


def insert_job(cur, job, workflow_id=None, depends_on=()):
    """Returns (job_id, created). Same idempotency_key twice -> the existing job."""
    cur.execute(
        """INSERT INTO jobs (type, payload, cron, max_attempts, backoff_s, timeout_s, idempotency_key, workflow_id, depends_on)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (idempotency_key) DO NOTHING RETURNING id""",
        (job.type, Jsonb(job.payload), job.cron, job.max_attempts, job.backoff_s, job.timeout_s,
         job.idempotency_key, workflow_id, list(depends_on)),
    )
    row = cur.fetchone()
    if row is None:
        cur.execute("SELECT id FROM jobs WHERE idempotency_key = %s", (job.idempotency_key,))
        return cur.fetchone()["id"], False

    cur.execute("SELECT now() AS now")
    now = cur.fetchone()["now"]
    if job.cron:
        due = next_cron(job.cron, now)
    else:
        due = job.run_at or now
    state = "WAITING" if depends_on else "SCHEDULED"
    cur.execute(
        "INSERT INTO runs (job_id, state, slot_at, due_at) VALUES (%s, %s, %s, %s) RETURNING id",
        (row["id"], state, due, due),
    )
    log_event(cur, cur.fetchone()["id"], None, state, "client", 0)
    return row["id"], True


@app.post("/jobs")
def submit_job(job: JobIn):
    if job.cron and job.run_at:
        raise HTTPException(400, "either run_at or cron, not both")
    if job.cron and not croniter.is_valid(job.cron):
        raise HTTPException(400, "invalid cron expression")
    with pool.connection() as conn, conn.cursor() as cur:
        job_id, created = insert_job(cur, job)
    return {"job_id": job_id, "created": created}


@app.post("/workflows")
def submit_workflow(wf: WorkflowIn):
    steps = {s.name: s for s in wf.steps}
    if len(steps) != len(wf.steps):
        raise HTTPException(400, "step names must be unique")
    for s in wf.steps:
        if s.cron:
            raise HTTPException(400, "workflow steps cannot be recurring")
        for d in s.depends_on:
            if d not in steps:
                raise HTTPException(400, f"step {s.name} depends on unknown step {d}")

    # topological order (Kahn): a step is inserted after all its dependencies, leftovers mean a cycle
    order, done = [], set()
    while len(order) < len(steps):
        ready_steps = [s for s in wf.steps if s.name not in done and all(d in done for d in s.depends_on)]
        if not ready_steps:
            raise HTTPException(400, "workflow has a cycle")
        for s in ready_steps:
            order.append(s)
            done.add(s.name)

    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO workflows DEFAULT VALUES RETURNING id")
        workflow_id = cur.fetchone()["id"]
        ids = {}
        for s in order:
            ids[s.name], _ = insert_job(cur, s, workflow_id, [ids[d] for d in s.depends_on])
    return {"workflow_id": workflow_id, "steps": ids}


@app.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: int):
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE jobs SET cancelled = true WHERE id = %s RETURNING id", (job_id,))
        if cur.fetchone() is None:
            raise HTTPException(404, "unknown job")
        cur.execute(
            "SELECT id, state, fence FROM runs WHERE job_id = %s AND state IN ('WAITING', 'SCHEDULED', 'DISPATCHED') FOR UPDATE",
            (job_id,),
        )
        open_runs = cur.fetchall()
        for r in open_runs:
            cur.execute("UPDATE runs SET state = 'CANCELLED' WHERE id = %s", (r["id"],))
            log_event(cur, r["id"], r["state"], "CANCELLED", "client", r["fence"])
        # a RUNNING run is only flagged, the worker sees it in the next heartbeat reply and stops
        cur.execute(
            "UPDATE runs SET cancel_requested = true WHERE job_id = %s AND state = 'RUNNING' RETURNING id", (job_id,)
        )
        running = cur.fetchall()
    if not open_runs and not running:
        return {"status": "already finished"}
    return {"status": "accepted"}


@app.get("/jobs/{job_id}")
def get_job(job_id: int):
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM jobs WHERE id = %s", (job_id,))
        job = cur.fetchone()
        if job is None:
            raise HTTPException(404, "unknown job")
        cur.execute("SELECT * FROM runs WHERE job_id = %s ORDER BY slot_at", (job_id,))
        job["runs"] = cur.fetchall()
    return job


@app.get("/jobs/{job_id}/history")
def get_history(job_id: int):
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT e.* FROM run_events e JOIN runs r ON r.id = e.run_id
               WHERE r.job_id = %s ORDER BY e.id""",
            (job_id,),
        )
        return cur.fetchall()


@app.get("/health")
def health():
    """For the load balancer and compose: this scheduler is up and reaches the database."""
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"scheduler_id": SCHEDULER_ID, "status": "ok"}


@app.get("/metrics")
def metrics():
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT state, count(*) AS n FROM runs GROUP BY state")
        states = {r["state"]: r["n"] for r in cur.fetchall()}
        # lateness = dispatched_at - slot_at of the first attempt, over the last 1000 dispatches
        cur.execute(
            """SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY l) AS p50,
                      percentile_cont(0.99) WITHIN GROUP (ORDER BY l) AS p99
               FROM (SELECT extract(epoch FROM dispatched_at - slot_at) * 1000 AS l FROM runs
                     WHERE dispatched_at IS NOT NULL AND attempt = 1 ORDER BY dispatched_at DESC LIMIT 1000) t"""
        )
        lateness = cur.fetchone()
    return {"scheduler_id": SCHEDULER_ID, "runs": states, "ready": ready.qsize(), "waiting_workers": waiting,
            "lateness_ms": {"p50": lateness["p50"], "p99": lateness["p99"]}}


# ---------- worker API ----------

class NextIn(BaseModel):
    worker_id: str


class HeartbeatRun(BaseModel):
    run_id: int
    fence: int


class HeartbeatIn(BaseModel):
    worker_id: str
    runs: list[HeartbeatRun]


class CompleteIn(BaseModel):
    worker_id: str
    run_id: int
    fence: int
    succeeded: bool
    result: dict | None = None
    error: str | None = None


@app.post("/next")
def next_run(w: NextIn):
    """Long poll: wait up to LONG_POLL_S for a run from the ready list and hand it to this worker.
    The UPDATE only matches while the run is still DISPATCHED by us, so a run that was cancelled
    or redispatched in the meantime is skipped, and no run is handed out twice."""
    global waiting
    with waiting_lock:
        waiting += 1
    worker_arrived.set()
    try:
        return wait_for_run(w)
    finally:
        with waiting_lock:
            waiting -= 1


def wait_for_run(w):
    end = time.monotonic() + LONG_POLL_S
    while (left := end - time.monotonic()) > 0:
        try:
            run = ready.get(timeout=left)
        except queue.Empty:
            break
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE runs SET state = 'RUNNING', fence = fence + 1, worker_id = %s,
                       lease_until = now() + make_interval(secs => %s)
                   WHERE id = %s AND state = 'DISPATCHED' AND attempt = %s AND scheduler_id = %s
                   RETURNING fence""",
                (w.worker_id, LEASE_S, run["run_id"], run["attempt"], SCHEDULER_ID),
            )
            row = cur.fetchone()
            if row is None:
                continue
            log_event(cur, run["run_id"], "DISPATCHED", "RUNNING", w.worker_id, row["fence"])
        return {"status": "ok", "fence": row["fence"], "lease_s": LEASE_S,
                **{k: run[k] for k in ("run_id", "job_id", "attempt", "type", "payload", "timeout_s", "due_at", "dispatched_at")}}
    return {"status": "empty"}


@app.post("/heartbeat")
def heartbeat(hb: HeartbeatIn):
    """Extends the lease, but only if the worker still holds the current fence."""
    replies = {}
    with pool.connection() as conn, conn.cursor() as cur:
        for r in hb.runs:
            cur.execute(
                """UPDATE runs SET lease_until = now() + make_interval(secs => %s)
                   WHERE id = %s AND fence = %s AND state = 'RUNNING' AND worker_id = %s
                   RETURNING cancel_requested""",
                (LEASE_S, r.run_id, r.fence, hb.worker_id),
            )
            row = cur.fetchone()
            if row is None:
                replies[r.run_id] = "lost"
            elif row["cancel_requested"]:
                replies[r.run_id] = "cancel_requested"
            else:
                replies[r.run_id] = "ok"
    return replies


@app.post("/complete")
def complete(c: CompleteIn):
    """A worker with an old fence (its lease expired, the run was retried) cannot commit a result."""
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT r.id, r.attempt, r.fence, r.cancel_requested, j.max_attempts, j.backoff_s
               FROM runs r JOIN jobs j ON j.id = r.job_id
               WHERE r.id = %s AND r.state = 'RUNNING' AND r.fence = %s
               FOR UPDATE OF r""",
            (c.run_id, c.fence),
        )
        run = cur.fetchone()
        if run is None:
            return {"status": "stale"}
        if c.succeeded:
            cur.execute(
                "UPDATE runs SET state = 'SUCCEEDED', result = %s, lease_until = NULL WHERE id = %s",
                (Jsonb(c.result), c.run_id),
            )
            log_event(cur, c.run_id, "RUNNING", "SUCCEEDED", c.worker_id, c.fence)
        else:
            retry_or_fail(cur, run, c.worker_id, c.error or "failed")
    return {"status": "ok"}
