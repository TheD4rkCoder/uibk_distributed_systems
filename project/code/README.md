# Distributed Task Scheduler – Code

CLARIFICATION: the code was written with an LLM (Claude), see the note at the top of every file.

MS3 state: the baseline (approach A, time-index polling) runs with several schedulers and a replicated database
(automatic failover), locally as compose replicas and on AWS as one VM per scheduler. The timer wheel (approach B) follows in MS4.

## What runs

| Container | File | Role |
| :--- | :--- | :--- |
| `monitor`, `db1`, `db2` | `db/`, `schema.sql` | replicated Postgres (pg_auto_failover), source of truth: `jobs`, `runs`, `run_events` (history). One node is primary, the other a synchronous standby; the monitor promotes the standby when the primary fails |
| `scheduler` (×3) | `scheduler.py` | FastAPI on port 8000 + background loop that polls Postgres every `POLL_S` |
| `lb` | `lb/haproxy.cfg` | HAProxy on port 8000, entry point for clients: round robin over the healthy schedulers (`GET /health`) |
| `worker` (×2) | `worker.py` | asks a scheduler for the next run (long poll), runs it, sends heartbeats, reports the result |

All schedulers are equal: any of them can answer any call, because all state is in Postgres and every
change is a conditional `UPDATE`. Clients go through `lb`, workers talk to the schedulers directly
(`scheduler` resolves to every replica, the worker picks a random one per call), so `lb` is not on the
path between workers and schedulers. A crashed scheduler is skipped by `lb` after ~2 s and by the workers on
the next connection error; the runs in its ready list are dispatched again after `CLAIM_TIMEOUT_S`.

The schedulers connect to `db1,db2` with `target_session_attrs=read-write`, so they always use the current
primary; every scheduler applies the (idempotent) `schema.sql` at startup. Commits wait for the standby,
so an acknowledged job survives the loss of the primary. Failover takes ~13-15 s
(tuned in `db/run.sh`, defaults ~55 s), see `experiments/db_faults.sh` and the MS3 report.

There is no separate queue: every scheduler keeps an in-memory ready list. Workers call `POST /next`,
which waits up to `LONG_POLL_S` for a run from that list and hands it out (`DISPATCHED → RUNNING`, `fence + 1`).
A scheduler only fills its ready list for the workers currently waiting on it (`/next` calls in progress), so
with several schedulers no run is parked at a scheduler that no worker asks; it stays `SCHEDULED` until a
scheduler with a waiting worker takes it.

Two background threads per scheduler. The dispatch thread, every 0.5 s and, while there is a backlog,
also as soon as a worker arrives at `/next`:
- `release_surplus`: more runs in the ready list than waiting workers (a worker gave up its long poll) → `SCHEDULED` again.
- `fetch_due`: `UPDATE ... WHERE state = 'SCHEDULED' AND due_at <= now() ... FOR UPDATE SKIP LOCKED` → `DISPATCHED`, into the ready list, at most one run per waiting worker. For cron jobs the next slot is created here.
  This is the only part approach B (timer wheel) replaces.

The housekeeping thread, every 0.5 s:
1. `expire_leases`: `RUNNING` runs without heartbeat → retry with backoff, or `FAILED` after `max_attempts`.
2. `redispatch_unclaimed`: `DISPATCHED` for longer than `CLAIM_TIMEOUT_S` (the scheduler holding it crashed) → `SCHEDULED` again.
3. `update_workflows`: `WAITING` steps → `SCHEDULED` when all dependencies succeeded, `CANCELLED` when one failed.

Every state change is a conditional `UPDATE` (`WHERE state = ... AND fence = ...`) plus a row in `run_events`
in the same transaction. A worker whose lease expired gets `lost` / `stale` and cannot commit a result anymore.

Job types for testing (`worker.py`): `echo` (returns the payload), `sleep` (`{"seconds": n}`), `fail`.

## Run locally

```bash
docker compose up -d --build          # monitor + db1 + db2, 3 schedulers, lb, 2 workers
SCHEDULERS=5 WORKERS=5 docker compose up -d   # scale at runtime (at most 10 schedulers, host ports 8001-8010)
docker compose stop scheduler         # (or docker kill <container>) to see the others take over
./run_tests.sh                        # 14 end-to-end tests on a fresh stack, through lb (wipes the db!)
docker compose down -v                # stop and delete the data
docker compose exec monitor pg_autoctl show state    # which db node is primary
./experiments/db_faults.sh            # kill / partition / pause a db node under load (CSV in experiments/results)
python3 experiments/plot_failover.py experiments/results out.png kill_primary kill_standby partition_primary pause_primary
```

## Run on AWS (learner lab)

```bash
cd infra
./deploy.sh                           # terraform + docker + code + stack, uses vockey / ~/Downloads/labsuser.pem
KEY_NAME=aws-key KEY=~/.ssh/aws_ed25519.pub ./deploy.sh test    # own key pair, also runs the tests
SCHEDULERS=3 WORKER_NODES=2 WORKERS=4 ./deploy.sh               # VM counts, worker containers per VM
terraform destroy                     # when done
```

One VM per role, each runs its services from the same compose file plus `compose.aws.yaml`
(deploy.sh writes a `.env` per VM):

| VM | Services | |
| :--- | :--- | :--- |
| `core` (t3.small) | `monitor`, `lb` | API at `http://<core>:8000` |
| `scheduler-N` (t3.small, default 2) | `db1` (data node `dbN`), `scheduler` | the db is replicated over the scheduler VMs; `DB_URL` lists all of them, `SCHEDULER_ID` = `scheduler-N` |
| `worker-N` (t3.micro, default 1) | `worker` ×4 | `SCHEDULER_URLS` = every scheduler VM |

All VMs are in one availability zone (one subnet, the db nodes accept connections from it).
Postgres is only reachable from the project's VMs, only the IP that ran terraform can reach SSH and port 8000.

## API examples

```bash
API=http://localhost:8000
curl -X POST $API/jobs -H 'content-type: application/json' -d '{"type": "sleep", "payload": {"seconds": 2}}'
curl -X POST $API/jobs -H 'content-type: application/json' -d '{"type": "echo", "run_at": "2026-12-10T12:00:00Z"}'
curl -X POST $API/jobs -H 'content-type: application/json' -d '{"type": "echo", "cron": "*/5 * * * * *"}'   # every 5 s
curl -X POST $API/workflows -H 'content-type: application/json' \
     -d '{"steps": [{"name": "a", "type": "echo"}, {"name": "b", "type": "sleep", "depends_on": ["a"]}]}'
curl $API/jobs/1            # definition + runs
curl $API/jobs/1/history    # every state change, with actor and fence
curl -X POST $API/jobs/1/cancel
curl $API/metrics           # runs per state, ready list + waiting workers of the answering scheduler, lateness p50/p99
curl $API/health            # which scheduler answered
curl http://localhost:8001/metrics   # one specific scheduler replica
```

Worker calls: `POST /next` (long poll), `POST /heartbeat`, `POST /complete`.

## Config (environment, see `compose.yaml`)

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `POLL_S` | 0.5 | poll interval Δ, bounds the lateness |
| `LEASE_S` | 10 | lease per claim, workers heartbeat every `LEASE_S / 3` |
| `CLAIM_TIMEOUT_S` | 30 | `DISPATCHED` but never handed out (the scheduler crashed) → `SCHEDULED` again |
| `LONG_POLL_S` | 20 | how long `/next` waits before answering `empty` |
| `READY_MAX` | 100 | max size of the ready list (backpressure) |
| `SCHEDULERS` | 3 | number of scheduler containers (local) |
| `WORKERS` | 2 | number of worker containers (local; per worker VM on AWS, default 4) |

## Changes compared to MS1

- `runs` got a `slot_at` (planned time) next to `due_at`: retries move `due_at` (backoff), the unique key is `(job_id, slot_at)`.
- No separate job queue: workers long-poll the scheduler (`/next`), which hands out runs from an in-memory ready list.
  Fewer components, claim and hand-out are one step, and A and B share everything except how the ready list is filled.
  R2 (global vs. per-partition queue) is dropped, we focus on R1.
- Transport decided: HTTP/JSON for clients and workers.
- Workflow steps are released / cancelled by the scheduler loop, not in `/complete`, so two steps finishing
  at the same time need no locking (a dependent step starts up to one poll interval later).
