# Distributed Task Scheduler – Code

CLARIFICATION: the code was written with an LLM (Claude), see the note at the top of every file.

MS2 state: the baseline (approach A, time-index polling) runs end to end on one node. Multi-node operation,
failover and the timer wheel (approach B) follow in MS3 / MS4.

## What runs

| Container | File | Role |
| :--- | :--- | :--- |
| `db` | `schema.sql` | Postgres, source of truth: `jobs`, `runs`, `run_events` (history) |
| `scheduler` | `scheduler.py` | FastAPI on port 8000 + background loop that polls Postgres every `POLL_S` |
| `worker` (×2) | `worker.py` | asks the scheduler for the next run (long poll), runs it, sends heartbeats, reports the result |

There is no separate queue: every scheduler keeps an in-memory ready list. Workers call `POST /next`,
which waits up to `LONG_POLL_S` for a run from that list and hands it out (`DISPATCHED → RUNNING`, `fence + 1`).

The scheduler loop does four things every 0.5 s:
1. `fetch_due`: `UPDATE ... WHERE state = 'SCHEDULED' AND due_at <= now() ... FOR UPDATE SKIP LOCKED` → `DISPATCHED`, into the ready list. For cron jobs the next slot is created here.
   This is the only part approach B (timer wheel) replaces.
2. `expire_leases`: `RUNNING` runs without heartbeat → retry with backoff, or `FAILED` after `max_attempts`.
3. `redispatch_unclaimed`: `DISPATCHED` for longer than `CLAIM_TIMEOUT_S` (the scheduler holding it crashed) → `SCHEDULED` again.
4. `update_workflows`: `WAITING` steps → `SCHEDULED` when all dependencies succeeded, `CANCELLED` when one failed.

Every state change is a conditional `UPDATE` (`WHERE state = ... AND fence = ...`) plus a row in `run_events`
in the same transaction. A worker whose lease expired gets `lost` / `stale` and cannot commit a result anymore.

Job types for testing (`worker.py`): `echo` (returns the payload), `sleep` (`{"seconds": n}`), `fail`.

## Run locally

```bash
docker compose up -d --build          # db, scheduler, 2 workers
WORKERS=5 docker compose up -d        # more workers
./run_tests.sh                        # 13 end-to-end tests on a fresh stack (wipes the db!)
docker compose down -v                # stop and delete the data
```

## Run on AWS (learner lab)

```bash
cd infra
./deploy.sh                           # terraform + docker + code + stack, uses vockey / ~/Downloads/labsuser.pem
KEY_NAME=aws-key KEY=~/.ssh/aws_ed25519.pub ./deploy.sh test    # own key pair, also runs the tests
terraform destroy                     # when done
```

Only the IP that ran terraform can reach SSH and port 8000.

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
curl $API/metrics           # runs per state, ready list size, lateness p50/p99
```

Worker calls: `POST /next` (long poll), `POST /heartbeat`, `POST /complete`.

## Config (environment, see `compose.yaml`)

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `POLL_S` | 0.5 | poll interval Δ, bounds the lateness |
| `LEASE_S` | 10 | lease per claim, workers heartbeat every `LEASE_S / 3` |
| `CLAIM_TIMEOUT_S` | 30 | `DISPATCHED` but never handed out → `SCHEDULED` again |
| `LONG_POLL_S` | 20 | how long `/next` waits before answering `empty` |
| `READY_MAX` | 100 | max size of the ready list (backpressure) |
| `WORKERS` | 2 | number of worker containers |

## Changes compared to MS1

- `runs` got a `slot_at` (planned time) next to `due_at`: retries move `due_at` (backoff), the unique key is `(job_id, slot_at)`.
- No separate job queue: workers long-poll the scheduler (`/next`), which hands out runs from an in-memory ready list.
  Fewer components, claim and hand-out are one step, and A and B share everything except how the ready list is filled.
  R2 (global vs. per-partition queue) is dropped, we focus on R1.
- Transport decided: HTTP/JSON for clients and workers.
- Workflow steps are released / cancelled by the scheduler loop, not in `/complete`, so two steps finishing
  at the same time need no locking (a dependent step starts up to one poll interval later).
