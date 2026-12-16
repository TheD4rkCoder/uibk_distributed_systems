# MS3: Distributed Topology & Resilience
## Team Members | Matriculation Nr.
- Odin Albrecht | 12405198
- David Mairhofer | 12425415
- Maximillian Steindl | 12413181
- Maurits van Staalduinen | 12408092

CLARIFICATION: code and text written with an LLM (Claude), reviewed and adjusted by us.

Task: multi-node operation with load distribution, state redundancy, and staying available / recovering when nodes fail.

We focus on two points:

- several equal schedulers: losing one costs nothing visible to clients
- replicated database: losing a database node loses no acknowledged job, ~15 s write outage

## Status
| Done | Open |
| :--- | :--- |
| several schedulers behind a load balancer, workers spread over all schedulers, replicated database with automatic failover, demand-driven dispatch, fault experiments locally and on AWS, everything deployed and tested on AWS | worker fault experiment (covered by MS2 lease tests), lateness under overload (R1, MS4/MS5) |

## Topology

![Topology](figures/topology.png)

| Component | Where (AWS) | Role |
| :--- | :--- | :--- |
| `lb` (HAProxy) | `core` VM | single entry point for clients, round robin over healthy schedulers (`GET /health` every 1 s, dead one out after ~2 s) |
| `monitor` (pg_auto_failover) | `core` VM | health-checks the db nodes, promotes the standby when the primary fails |
| `scheduler` | one per `scheduler-N` VM | same code everywhere, no own state; all state in Postgres, every transition a conditional `UPDATE`, polling with `SKIP LOCKED` |
| `db1` (Postgres data node) | one per `scheduler-N` VM | primary + synchronous standby; state stays on the scheduler nodes (MS1 feedback) |
| `worker` ×4 | `worker-N` VM | talk to the schedulers directly (random order per call), not through `lb` |

- Why schedulers needed almost no change: state was already in Postgres since MS2, so N schedulers = N copies of the same process.
- Why workers bypass `lb`: `lb` is then not a single point of failure for job execution.
- Deployment: `infra/deploy.sh` = terraform + docker + one `.env` per VM; `compose.aws.yaml` holds the AWS differences.

## Load Distribution
- Clients: round robin by `lb`.
- Workers: random scheduler per call.
- Dispatch only to waiting workers (fix found while testing with more than one scheduler):
  - problem: every scheduler filled its ready list (job `SCHEDULED -> DISPATCHED`, bound to itself) even if no worker was polling it; a run could sit there until `CLAIM_TIMEOUT_S` (30 s)
  - fix: a scheduler takes at most as many due runs as it has open `/next` calls (`room = min(READY_MAX, waiting) - ready`); surplus stays `SCHEDULED` and a scheduler with a waiting worker gets them via `SKIP LOCKED`. if the ready list holds more runs than workers are waiting (a worker gave up), the scheduler sets the extra runs back to `SCHEDULED` in the next loop, instead of after 30 s.
  - `CLAIM_TIMEOUT_S` now only matters when a scheduler crashes
  - dispatch now has its own thread that, while there is a backlog, also wakes up when a worker arrives (`/next`). Before, we had the problem that a scheduler only refills its ready list every `POLL_S`, bottlenecking throughput to max one run per worker per `POLL_S`

![Worst-case wait of a due run while some worker is idle, calculated from the config (POLL_S = 0.5 s, CLAIM_TIMEOUT_S = 30 s), not measured](figures/lateness_bound.png)

Side effect: `dispatched_at` is now close to the hand-out time, so lateness also includes waiting for a free worker. For R1, experiments need enough workers so the scheduler is what is measured.

New test: `test_run_stays_scheduled_while_no_worker_waits`; all tests now go through `lb`, so their calls are spread over 3 schedulers.

## State Redundancy: Replicated Database

Postgres was the last single point of failure and holds all state. Marlon suggested trying to keep state on the scheduler nodes to accept larger simultaneous failures.

- pg_auto_failover: primary (on one scheduler VM) + synchronous standby (on all other scheduler VMs) + monitor (in core VM; health-checks the nodes and promotes the standby when the primary fails). We kept Postgres (`SKIP LOCKED`, `now()` as clock) and did not build our own consensus.
- Synchronous commit: a job is acknowledged (return 200 to user request) only after the standby has it, so losing the primary loses no acknowledged job.
- Schedulers: `DB_URL` lists all nodes with `target_session_attrs=read-write`, so new connections find the current primary.
- Standby down: primary falls back to async replication and keeps writing.
- Limits and scaling trade-offs:
  - Monitor SPOF (for failover recovery): if the monitor dies, the current primary keeps serving, but a primary crash will not trigger failover. LLM suggested "Patroni + etcd removes this at the cost of 3+ consensus nodes" but don't want to blindly follow suggestions; we've not yet informed ourselves about it (or similar potentially better setups).
  - Single-primary write bottleneck: all writes (`UPDATE runs`, `INSERT run_events`, `SKIP LOCKED` polls) from every scheduler still hit one primary. Scaling past one primary requires partitioning/sharding state, or cutting polling load (timer wheel in MS4).
  - Coupled scheduler + DB scaling: putting a Postgres replica on every scheduler VM works for 2–3 VMs, but does not scale to many schedulers. `pg_auto_failover` only waits for 1 sync standby by default (`number_sync_standbys = 1`), to guarantee at least one other node has the updates, but the primary still streams to every standby (extra CPU/network for zero extra write throughput). Beyond a few nodes, DB nodes should be fixed (2–3) and stateless schedulers scaled independently for this approach

## Fault Experiments
Setup (`experiments/failover.py`): submit 10 echo jobs/s through `lb` for 60 s, inject the fault at 15 s, afterwards check that every acknowledged job reached `SUCCEEDED`.

### Locally (docker compose, `experiments/db_faults.sh`)

![Submits around a database fault](figures/db_failover.png)

- Why default failover took 55 s and how we got it to ~15 s (can be tuned in `db/run.sh`, `scheduler.py`, `compose.yaml`):

| Step | Setting | Default | Tuned | What it does |
| :--- | :--- | :--- | :--- | :--- |
| 1. Detect dead primary | unhealthy timeout (`node_considered_` `unhealthy_timeout`) | 20 s | 4 s | monitor waits this long without health checks before marking primary unhealthy |
| 2. Promote standby | demote timeout (`primary_demote_` `timeout`) | 30 s | 8 s | monitor waits this long before promoting standby |
| 3. Self-demote (split-brain guard) | partition timeout (`network_partition_` `timeout`) | 20 s | 5 s | isolated primary demotes itself if it reaches neither monitor nor standby; 5 s < 8 s ensures old primary stops writing before standby takes over |
| 4. Schedulers reconnect | `psycopg_pool` backoff + TCP timeouts | 1, 2, 4, 8… s / OS min | 0.5 s / ~3 s | fixed 0.5 s retry; `tcp_user_timeout=3000` + keepalives drop silently partitioned (=split network) sockets in ~3 s |

- Partition primary (remove it from the network): 13 s outage (without the TCP settings, sockets hung for minutes and never recovered).
- Kill standby: 2 s outage (sync writes pause until monitor switches primary to async (no longer waiting for the secondary db to respond before responding 200 to user request)).
- Pause primary (30 s frozen): 17 s outage + short blip on unpause while it rejoins as standby.
- 0 acknowledged jobs lost in all runs.

### On AWS (2 scheduler VMs, 1 worker VM with 4 workers, `experiments/aws_faults.sh`)

![Submits around a fault on AWS](figures/aws_faults.png)

| Fault | Failed submits | Outage | Acknowledged but lost | Max lateness after fault |
| :--- | :--- | :--- | :--- | :--- |
| kill scheduler (on the standby VM) | 0 / 600 | 0 s | 0 | before worker fix: 16.7 s, after: 0.5 s |
| kill scheduler VM's containers (scheduler + db primary) | 152 / 600 | 12.7 s window (~15 s of failed submits) | 0 | before worker fix: 8.2 s, after: 0.5 s |

- Lateness per 5 s bucket (`dispatched_at - slot_at`), with both schedulers up: max 0.5 s = `POLL_S`.
- Kill scheduler, before the fix: lateness grew linearly to 16.7 s, although no submit failed. Cause and fix below (problem 4).

## Execution on AWS
Full output: [`code/experiments/results/aws_proof.txt`](../code/experiments/results/aws_proof.txt), CSVs in `code/experiments/results/aws_*.csv`.

Tests through `lb` (`./deploy.sh test`):
```
tests/test_scheduler.py::test_one_shot_job_runs_to_success PASSED        [  7%]
...
tests/test_scheduler.py::test_workflow_with_cycle_is_rejected PASSED     [100%]
============================= 14 passed in 17.75s ==============================
```

Running containers and load balancing:
```
## core 34.228.224.3                       ## scheduler-1 13.217.82.112
scheduler-lb-1  Up 11 minutes              scheduler-db1-1  Up 27 seconds (healthy)
scheduler-monitor-1  Up 11 minutes (healthy)   scheduler-scheduler-1  Up 24 seconds (healthy)
## scheduler-2 100.30.186.3                ## worker-1 13.217.108.230
scheduler-db1-1  Up 11 minutes (healthy)   scheduler-worker-1 .. -4  Up 10 minutes
scheduler-scheduler-1  Up 4 minutes (healthy)

$ for i in 1 2 3 4; do curl http://<core>:8000/health; done
{"scheduler_id":"scheduler-2","status":"ok"}
{"scheduler_id":"scheduler-1","status":"ok"}
{"scheduler_id":"scheduler-2","status":"ok"}
{"scheduler_id":"scheduler-1","status":"ok"}
```

Experiment output (after worker fix):
```
=== kill_scheduler (scheduler on 13.217.82.112)
submits 600, acknowledged 600, failed 0, failure window 0.0s, max latency 0.5s
acknowledged but not SUCCEEDED after 90s: 0 []
=== kill_node (scheduler db1 on 13.217.82.112)
submits 600, acknowledged 448, failed 152, failure window 12.7s, max latency 3.2s
acknowledged but not SUCCEEDED after 90s: 0 []
```

Database after `kill_node` (db2 promoted, db1 rejoined as standby):
```
Name |  Node |         Host:Port |       TLI: LSN |   Connection |      Reported State |      Assigned State
-----+-------+-------------------+----------------+--------------+---------------------+--------------------
 db1 |     1 | 172.31.40.60:5432 |   4: 0/90000F8 |    read-only |           secondary |           secondary
 db2 |     2 | 172.31.47.61:5432 |   4: 0/90000F8 |   read-write |             primary |             primary
```

## Problems Encountered
| # | Problem | Fix |
| :--- | :--- | :--- |
| 1 | AWS: scheduler on the same VM as the db primary could not connect (`no pg_hba.conf entry for host "172.19.0.2"`): bridge network keeps the container IP, pg_hba only allows the VPC subnet. Tests still passed, because `lb` routed everything to the other scheduler | scheduler uses `network_mode: host` on AWS, like the db nodes |
| 2 | `aws_faults.sh` restart failed: `docker compose start` checks `depends_on`, the monitor is on another VM | `docker compose up -d --no-deps` |
| 3 | local db experiments: default failover 55 s, partition never recovered, stale pid files blocked rejoin | tuned timeouts, TCP keepalives, pid files removed at start (see local experiments) |
| 4 | after killing one scheduler, lateness grew to 16.7 s at 10 jobs/s: workers slept 1 s after every unreachable scheduler, i.e. on ~half of their polls | worker sleeps only if all schedulers failed |
| 5 | with one run per waiting worker per poll, 2 workers handled only ~4 runs/s | dispatch thread wakes on worker arrival |

## Run

Local:
```bash
cd code
docker compose up -d --build                   # monitor + db1 + db2, 3 schedulers, lb (:8000), 2 workers
SCHEDULERS=5 WORKERS=5 docker compose up -d    # scale (max 10 schedulers locally: host ports 8001-8010)
./run_tests.sh                                 # 14 tests through lb
./experiments/db_faults.sh                     # local db fault experiments (~6 min)
```

AWS setup:

- Local tools needed: `terraform`, `ssh`, `rsync`, `python3` (plus `matplotlib` for `plot_failover.py`).
- AWS Learner Lab credentials: copy the session block (`[default]` with `aws_access_key_id`, `aws_secret_access_key`, `aws_session_token`) into `~/.aws/credentials` (`chmod 600 ~/.aws/credentials`). Region is `us-east-1` (`infra/main.tf`).
- SSH key: download `labsuser.pem` from the Learner Lab to `~/Downloads/labsuser.pem` and run `chmod 600 ~/Downloads/labsuser.pem` (default key pair name is `vockey`). To use a different key, pass `KEY=/path/to/key.pem KEY_NAME=<name>`.
- Network access: `infra/main.tf` fetches the caller's public IP (`checkip.amazonaws.com`) and restricts SSH (22) and the API (8000) to that IP. If your IP changes, re-run `./deploy.sh` or `terraform apply`.

AWS commands:
```bash
cd code/infra
./deploy.sh test                               # 2 scheduler VMs, 1 worker VM, runs the 14 tests
cd .. && ./experiments/aws_faults.sh           # AWS fault experiments (~8 min)
cd infra && terraform destroy                  # tear down VMs (lab budget)
```
