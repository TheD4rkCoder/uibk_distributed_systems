# MS3: Distributed Topology & Resilience
## Team Members | Matriculation Nr.
- Odin Albrecht | 12405198
- David Mairhofer | 12425415
- Maximillian Steindl | 12413181
- Maurits van Staalduinen | 12408092

CLARIFICATION: code and text written with an LLM (Claude), reviewed and adjusted by us.

**Task:** multi-node operation with load distribution, state redundancy/partitioning, and staying available and recovering from faults, network delays and node loss.

## Status
| Done | Open |
| :--- | :--- |
| several schedulers, load balancer, workers spread over all schedulers, one VM per role on AWS, demand-driven dispatch, replicated database with automatic failover, db fault experiments | one scheduler doing housekeeping, scheduler / worker fault experiments, run everything on AWS |

Locally, only 10 schedulers can be run because the host port range is 8001-8010 and the server template in `/lb/haproxy.cfg` keeps 10 slots for the scheduler. This isn't an issue since the entire point of the project is to make it distributed and if it is ever needed higher it would just require to change the parameters mentioned before.

## Topology

![Topology](figures/topology.png)

| What was needed | Why | How |
| :--- | :--- | :--- |
| several schedulers | MS1: no single scheduler required | compose `replicas: ${SCHEDULERS:-3}`; on AWS one VM per scheduler (`terraform` var `schedulers`). Nothing else had to change: all state is in Postgres, every transition is a conditional `UPDATE`, polling uses `SKIP LOCKED` |
| one entry point for clients | one address for clients, while the schedulers can come and go | HAProxy (`lb`), round robin, `GET /health` every 1 s, a dead scheduler is out after ~2 s, retries only requests that never reached a scheduler (no duplicate POST) |
| workers spread over all schedulers | before, every heartbeat / complete went to the first URL, so one scheduler got all worker traffic | worker resolves `scheduler` to all replicas (DNS), random order on every call; workers bypass `lb`, so the load balancer is not a single point of failure for them |
| deployment per role | multi-node, reproducible | `core` VM: db monitor + lb; `scheduler-N` VMs: scheduler + one db node; `worker-N` VMs. `deploy.sh` writes a `.env` per VM, `compose.aws.yaml` holds the differences |

## Dispatch Only to Waiting Workers
**Problem:** each scheduler filled its ready list (`SCHEDULED → DISPATCHED`, bound to itself) whether or not a worker was asking it. With N schedulers a run could sit at a scheduler no worker was polling, while workers waited at another one. It was only freed after `CLAIM_TIMEOUT_S` (30 s), and could then end up at an idle scheduler again.

**Fix:**
- Each scheduler counts its open `/next` calls and takes at most that many due runs (`room = min(READY_MAX, waiting) - ready`). A scheduler without a waiting worker takes none; the runs stay `SCHEDULED` and a scheduler with a waiting worker gets them via `SKIP LOCKED`.
- `release_surplus`: if the ready list holds more runs than workers are waiting (a worker gave up), the scheduler sets the extra runs back to `SCHEDULED` in the next loop, instead of after 30 s.
- `CLAIM_TIMEOUT_S` now only matters when a scheduler crashed.
- Found in the db experiments: with one run per waiting worker per poll, 2 workers handled only ~4 runs/s (lateness grew to 40 s at 10 jobs/s). Dispatch now has its own thread that, while there is a backlog, also wakes up when a worker arrives at `/next`. Throughput is then bounded by the worker round trip, not by `POLL_S`; with nothing due, the database load stays one query per `POLL_S`.

![Worst-case wait of a due run while some worker is idle, calculated from the config (POLL_S = 0.5 s, CLAIM_TIMEOUT_S = 30 s), not measured](figures/lateness_bound.png)

Side effect: `dispatched_at` is now close to the hand-out time, so lateness also includes waiting for a free worker. For R1, experiments need enough workers so the scheduler is what is measured.

New test: `test_run_stays_scheduled_while_no_worker_waits`; all tests now go through `lb`, so their calls are spread over 3 schedulers.

## Replicated Database
**Why:** Postgres was the last single point of failure and holds all state. MS1 asked for a replicated database; the MS1 feedback suggested keeping state on the scheduler nodes and accepting larger simultaneous failures.

**How:**
- **pg_auto_failover:** a primary with a synchronous standby (`db1`, `db2`); on AWS one data node per scheduler VM. A monitor (on `core`) health-checks the nodes and promotes the standby when the primary fails. We kept Postgres (`SKIP LOCKED`, conditional `UPDATE`s, `now()` as clock) and did not build our own consensus.
- **Schedulers:**
  - `DB_URL` lists all nodes with `target_session_attrs=read-write`, so a new connection always reaches the current primary.
  - Every scheduler applies the idempotent schema at startup.
- **Synchronous commit:** a job is acknowledged only after the standby has it, so losing the primary loses no acknowledged job. If the standby fails, the primary falls back to asynchronous replication and keeps writing.

**Experiment:** submit 10 jobs/s through `lb` while 3 schedulers and 2 workers run, inject a fault after 15 s, then check that every acknowledged job ran (`experiments/db_faults.sh`). **In all runs, 0 acknowledged jobs were lost.**

![Submits around a database fault](figures/db_failover.png)

What the experiments showed and what we changed:
- **Default timeouts (top row): 55 s outage.** The monitor waits 20 s before calling a node unhealthy and another 30 s before promoting; on top of that, the connection pool's reconnect backoff doubles (1, 2, 4, 8 … s). Now the node is unhealthy after 4 s and promoted after 8 s, and the pool retries every 0.5 s: **15 s**.
  - Split-brain protection is kept: an isolated primary demotes itself after 5 s, before the monitor promotes the standby after 8 s.
- **Partition primary: first no recovery at all.** Connections to the cut-off node hung, because TCP only gives up after minutes. `tcp_user_timeout` and keepalives in `DB_URL` now drop them after ~3 s, and a larger pool lets new connections reach the new primary: **13 s**.
- **Kill standby: 2 s.** Commits wait for the standby until the monitor switches the primary to asynchronous replication.
- **Pause primary (frozen, not crashed): 17 s.** Failover as for a crash, plus a short blip when the frozen node resumes, its old connections break, and it rejoins as standby.
- **Rejoin:** a crashed node restarted with `docker start` rejoins as standby in ~11 s (pg_rewind). Before that, stale pid files in `/tmp` made pg_autoctl refuse to start; they are now removed at container start.
- **Workers:** calls to a scheduler without a database (HTTP 500) no longer crash the worker. It tries another scheduler and keeps retrying `/complete` for 3 leases.

**Limit:** the monitor is a single point of failure for *failover* only. If it is down, the current primary keeps serving, but a second failure is not handled. A Patroni + etcd setup would remove that but needs at least 3 more nodes.

## Run
```bash
cd code
docker compose up -d --build                   # monitor + db1 + db2, 3 schedulers, lb (:8000), 2 workers
SCHEDULERS=5 WORKERS=5 docker compose up -d    # scale at runtime
./run_tests.sh                                 # 14 tests through lb
./experiments/db_faults.sh                     # db fault experiments (~6 min)
cd infra && SCHEDULERS=2 WORKER_NODES=1 ./deploy.sh test   # AWS
```
