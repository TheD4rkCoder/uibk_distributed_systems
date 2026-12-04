# MS1
## Team Members | Matriculation Nr.
- Odin Albrecht | 12405198
- David Mairhofer | 12425415
- Maximillian Steindl | 12413181
- Maurits van Staalduinen | 12408092

Claude Sonnet 5.5 used for handin formating, table formating, and clearer wording


## Initial Problem
**Distributed Task Scheduler & Job Queue**
We build a distributed task scheduler and job queue: delayed, recurring and multi-step jobs are executed on a pool of workers. This requires accurate timing, exclusive work assignment, and safe recovery when schedulers or workers crash or stall mid-task.

## State-of-the-art Exploration | Concrete Research Plan Comparing two Approaches
The main task of a scheduler is to determine when a job is due. Industry uses two families of approaches.

| | Time-Index Polling | Timer Wheel |
| :--- | :--- | :--- |
| Idea | jobs live in a store indexed by `due_at`, schedulers repeatedly query `due_at <= now()` | jobs live in memory in a ring of time buckets, a ticker advances one slot per tick and fires it |
| Insert | O(log n) index write | O(1) |
| Find due | O(log n + k) per poll, also when nothing is due | O(1) per tick (amortized, hierarchical cascade) |
| Lateness | between 0 and Δ + query time (Δ = poll interval) | around 1 tick, if the owner keeps up |
| Store load | ∝ schedulers × poll rate, independent of job count | no store queries while waiting, state is in memory |
| Coordination | row locks / `SKIP LOCKED` per poll | single owner per wheel |
| Durability | store is durable, schedulers are stateless | in memory, lost on crash unless backed by a log/store |
| Failover | no rebuild, remaining schedulers keep polling | new owner must rebuild the wheel before firing |

### Time-Index Polling
Jobs are rows/entries keyed by their due time. Schedulers poll periodically, e.g. in SQL:

```sql
SELECT id FROM jobs
WHERE state = 'SCHEDULED' AND due_at <= now()
ORDER BY due_at
LIMIT 100
FOR UPDATE SKIP LOCKED;
```

The selected rows are marked as claimed in the same transaction and handed to a queue or worker.

Strengths:
- Store is the single source of truth, schedulers are stateless and interchangeable.
- A crashed scheduler needs no state recovery, its uncommitted claims are released by the store.
- Backlog size is bounded by disk, not RAM.
- One clock (the store's `now()`), so scheduler clock skew does not matter.

Weaknesses:
- Precision is bounded by the poll interval Δ, a shorter Δ means more queries.
- Queries also run when nothing is due.
- Index and lock contention grows with the number of schedulers and the backlog.
- Bursts (many jobs due in the same second) are drained in `LIMIT`-sized batches, so lateness grows with burst size.

#### Currently Implemented by
> Netflix: dyno-queues (used by Conductor), Redis sorted set per shard with score = delivery time, consumers poll the range `[0, now]` and move items to an unacked set with a timeout. 
> Meta: FOQS, priority queue on sharded MySQL, items have a `deliver_after` time and priority, a prefetcher polls the ready index of each shard, items are leased to consumers and redelivered after the lease expires. 
> Dropbox: ATF (Async Task Framework), tasks stored in Edgestore with their scheduled time, store consumers poll for due tasks and push them to Kafka, executors heartbeat and report status. 
> Airbnb: Dynein, scheduled jobs stored in DynamoDB partitioned by time, schedulers poll their partitions for due jobs and push them to SQS, short delays go straight to SQS delay queues.

Open-source examples:
- Quartz JDBC JobStore: `NEXT_FIRE_TIME` column, cluster nodes poll and take a DB row lock.
- Sidekiq: scheduled and retry jobs in a Redis sorted set, polled every few seconds.
- Airflow 2 HA scheduler, Oban, River, que: PostgreSQL `FOR UPDATE SKIP LOCKED`, so multiple schedulers poll without blocking each other.

### Timer Wheel
Introduced by Varghese & Lauck (1987), "Hashed and Hierarchical Timing Wheels".

A ring of `S` slots of width `t` (the tick). A job due at time `T` goes into slot `(T / t) mod S`, a pointer advances one slot per tick and fires everything in the current slot.
- **Hashed wheel**: jobs further away than `S · t` stay in the slot with a remaining-rounds counter.
- **Hierarchical wheel**: several wheels with coarser ticks (like seconds/minutes/hours), jobs cascade down to finer wheels as their time approaches.

Strengths:
- O(1) insert, cancel and fire, independent of the number of pending jobs.
- Precision around the tick size, no polling of an external store.
- Jobs due in the same slot are fired together.

Weaknesses:
- State is in memory: bounded by RAM and lost on crash unless persisted separately.
- One owner per wheel, scaling requires partitioning jobs across wheels.
- Failover needs a rebuild of the wheel from durable state before jobs can fire again.
- Relies on the local clock of the owner.

#### Currently Implemented by
> Apache Kafka: request purgatory (delayed produce/fetch requests), hierarchical timing wheels, a `DelayQueue` of non-empty buckets advances the clock so empty ticks are skipped.
> Netty: `HashedWheelTimer`, hashed wheel for large numbers of IO and connection timeouts.
> Linux kernel: timer wheel for kernel timers, reworked in 4.8 to non-cascading levels (less precision for far timers in exchange for cheaper inserts).

### Existing Hybrids
- Kafka: wheel for buckets, priority queue (`DelayQueue`) to skip empty ticks.
- Airbnb Dynein: polling for far jobs, queue-native delay (SQS) for near jobs.
- Apache Pulsar: delayed delivery tracked in memory per subscription, bucket-based tracker persisted in snapshots for large backlogs.

### References
- G. Varghese, T. Lauck, "Hashed and Hierarchical Timing Wheels: Data Structures for the Efficient Implementation of a Timer Facility", SOSP 1987.
- Confluent blog, "Apache Kafka, Purgatory, and Hierarchical Timing Wheels", 2015.
- Netflix Tech Blog, "Distributed delay queues based on Dynomite", 2017.
- Engineering at Meta, "FOQS: Scaling a distributed priority queue", 2021.
- Dropbox Tech Blog, "Dropbox's Asynchronous Task Framework", 2020.
- Airbnb Engineering, "Dynein: Building an Open-source Distributed Delayed Job Queueing System", 2019.



## System Architecture

### Approach A: Time-Index Polling (distributed scheduler)
Jobs are stored as rows in a replicated database, indexed by their due time. Multiple schedulers share the work of polling the database for due jobs and writing them into a job queue that the workers consume. Open point: which jobs each scheduler checks, e.g. all schedulers poll the full index with `FOR UPDATE SKIP LOCKED`, or each scheduler polls only its own partition of jobs. Schedulers keep no job state, so when one crashes the others continue polling. The database is the source of truth and the only clock. Precision is bounded by the poll interval, and database load grows with schedulers × poll rate.

### Approach B: Timer Wheel (scheduler-driven)
Jobs are persisted in the same database, but due-time detection moves into the scheduler nodes. Each scheduler owns a share of the jobs and keeps them in an in-memory hierarchical timer wheel, where inserting a job costs O(1). When a slot's tick fires, the scheduler marks its jobs as dispatched in the database and writes them into the job queue. Workers send heartbeats to their scheduler, which detects dead or stalled workers and reassigns their jobs. Expected precision is around one tick, to be verified under load. If a scheduler crashes, another one takes over its share and rebuilds the wheel from the database before firing again.

Presisting state across schedulers, and accept large enough simultaneous failures as possible cases. This may remove the need for a global database for recovery.

### Scheduler-Agnostic Design
Both approaches hand due jobs to the workers through a job queue. Options:
- Global queue: every scheduler writes to it, every worker consumes from it. Simple load balancing, possible contention.
- One queue per worker partition: less contention, possible load imbalance.

Workers send heartbeats to the scheduler, which detects dead or dying workers.

Open questions:
- How a scheduler failure affects each approach and each queue option.
- Omitting the scheduler in Time-Index Polling (workers poll the database directly): compare with and without scheduler, check contention. [DONTDO]
- Distributed databases


## Research Question

R1: Under growing backlogs and bursty due times, how do time-index polling and a database-backed timer wheel trade off scheduling lateness against database load, and how long are jobs delayed when a scheduler crashes?

R2: Does one job queue per worker partition reduce dispatch contention compared to a global queue, and what does it cost in load imbalance and in the impact of a failing partition?

## Interface
Contracts between client, schedulers, job queue, workers and database. Same for both approaches unless marked.

```
                      write / CAS
client ──► scheduler ◄────────────► database
            │    ▲    fetch due jobs (A: poll, B: load share)
   dispatch │    │
            ▼    │ claim / heartbeat / complete
        job queue│
            │    │
            ▼    │
         worker ─┘
```

### Client → System
| Call | Input | Output |
| :--- | :--- | :--- |
| `submit_job` | `type`, `payload`, `run_at` or `cron`, `max_attempts`, `backoff`, `timeout`, `idempotency_key` | `job_id` |
| `submit_workflow` | steps with `depends_on` | `workflow_id`, step ids |
| `cancel_job` | `job_id` | accepted / already finished |
| `get_job` | `job_id` | definition, current state |
| `get_history` | `job_id` | runs and attempts with times, worker, result, error |

- Same `idempotency_key` twice → same `job_id`, client retries do not create duplicates.
- Workflows with cycles or unknown dependencies are rejected.
- B: a new job is also inserted into the wheel of the scheduler owning its share.

### Scheduler → Job Queue
Dispatch message, one per due run:

| Field | Meaning |
| :--- | :--- |
| `run_id`, `job_id`, `attempt` | which run |
| `payload`, `timeout` | what to execute |
| `due_at`, `dispatched_at` | for lateness measurement |
| `scheduler_id` | where to claim / heartbeat |

- At-least-once delivery, duplicates are filtered by `claim`.
- Global queue or one queue per worker partition: TODO.

### Worker ↔ Scheduler
| Call | Input | Output |
| :--- | :--- | :--- |
| `claim` | `worker_id`, `run_id` | `fence`, `lease_until` / `rejected` |
| `heartbeat` | `worker_id`, `run_id`s + `fence`s | lease extended / `cancel_requested` / `lost` |
| `complete` | `run_id`, `fence`, `succeeded` / `failed`, result or error | ok / `stale` |

- Worker takes a message from the queue, then `claim`s it; only one claim per run attempt succeeds.
- `fence` increases on every claim, calls with an old fence are rejected, so a worker that lost its lease cannot commit a result.
- `rejected` / `lost` / `stale` → worker drops the run.
- No heartbeat until `lease_until` → scheduler expires the run, retry with `attempt + 1`.
- Execution is at-least-once: `run_id:attempt` is passed to the job as idempotency key for its side effects.
- If `scheduler_id` is unreachable, the worker sends to another scheduler (A: any, B: new owner of the share).

### Scheduler ↔ Database
All state changes are conditional writes (compare-and-set on `state` / `fence`), so concurrent schedulers cannot both apply the same transition.

| Operation | Effect |
| :--- | :--- |
| `insert` | new job + first run, `SCHEDULED` |
| `fetch_due` | A: poll `due_at <= now()` (full index with `SKIP LOCKED` or own partition: TODO) / B: load own share into the wheel |
| `mark_dispatched` | `SCHEDULED → DISPATCHED`, then publish to queue |
| `claim` | `DISPATCHED → RUNNING`, `fence + 1`, set `lease_until` |
| `extend_lease` | if `fence` matches |
| `finish` | if `fence` matches: `RUNNING → SUCCEEDED`, or on error `→ SCHEDULED` (retry) / `FAILED` (last attempt) |
| `expire` | `RUNNING → SCHEDULED` (retry) / `FAILED` if `lease_until < now()`, `fence + 1` |
| `redispatch` | `DISPATCHED → SCHEDULED` if not claimed within the claim timeout |

### Scheduler ↔ Scheduler (B, A if partitioned)
- Ownership of job shares: acquire, renew, release, takeover on crash.
- Mechanism and lease duration: TODO.

### Transport
TODO: e.g. HTTP/JSON for clients, gRPC between workers and schedulers.



## State Model
The database is the source of truth. Everything else (wheel, queue messages, worker progress) can be rebuilt from it or is retried.

### Data
| Table | Content |
| :--- | :--- |
| `jobs` | definition: `type`, `payload`, `run_at` / `cron`, `max_attempts`, `backoff`, `timeout`, `idempotency_key` (unique), `depends_on` |
| `runs` | one per execution slot (one-shot job, recurrence, workflow step): `state`, `due_at`, `attempt`, `fence`, `worker_id`, `scheduler_id`, `lease_until`, `cancel_requested`; unique (`job_id`, `due_at`) |
| `run_events` | append-only history: `run_id`, time, old → new state, actor, `fence` |

### Run States
```
WAITING ──(all deps SUCCEEDED)──► SCHEDULED ◄─────────────────────┐
                                      │ due_at <= now             │ claim timeout
                                      ▼                           │
                                  DISPATCHED ─────────────────────┤
                                      │ claim (fence + 1)         │ error / lease expired,
                                      ▼                           │ attempts left (attempt + 1, backoff)
                                   RUNNING ───────────────────────┘
                                      │
                          ┌───────────┴───────────┐
                          ▼ ok                    ▼ error, last attempt
                      SUCCEEDED                FAILED
```

- `CANCELLED` from `WAITING` / `SCHEDULED` / `DISPATCHED` directly, from `RUNNING` via `cancel_requested` in the heartbeat reply.
- Workflow step whose dependency ends `FAILED` / `CANCELLED` → `CANCELLED`.
- Recurring job: the next run (`due_at` = next cron time after the current `due_at`) is inserted when the current run is dispatched; the unique key blocks duplicates.
- Every transition is a conditional write on `state` (and `fence` for worker calls) and appends to `run_events` in the same transaction.

### Where State Lives
| State | Location | After crash |
| :--- | :--- | :--- |
| jobs, runs, history | database | replicated (TODO: setup) |
| due jobs in memory | B: scheduler wheel | new owner reloads its share from the database |
| dispatch messages | job queue | `DISPATCHED` without claim → `SCHEDULED` after claim timeout |
| running execution | worker | lease expires → retry |
| share ownership | TODO (B, A if partitioned) | lease expires → takeover |



## Availability/Resilience Goals
Failure model: crash-stop and crash-recover of any node, process pauses (e.g. GC, `SIGSTOP`), network delay and partitions, lost or duplicated queue messages. No Byzantine nodes.

### Deployment & Scale
- Every component (database, schedulers, job queue, workers) runs in a container, the cluster is provisioned with Terraform, so the same setup is started, scaled and torn down with one command per step.
- Schedulers and workers are added or removed at runtime without restarting the others. New workers start pulling from the queue, new schedulers take over a share of the polling (A) or of the jobs (B).
- No single scheduler is required: concurrent requests from many workers are spread over all schedulers.

### Service Boundaries & Coordination
- Workers only talk to the job queue and the schedulers, never to the database, so the database is not exposed to the worker pool.
- Workers pull work and the scheduler never waits on a worker, so a slow or distant worker only delays its own runs.
- Timeouts (claim timeout, lease, heartbeat interval) are configurable and set relative to the measured round-trip time, so higher latency (e.g. workers in another region) does not cause false lease expiries or rejected claims. Trade-off: longer timeouts mean slower detection of dead workers.
- Heartbeat interval at most a third of the lease, so one lost heartbeat does not expire a run.

### Asynchronous Decoupling & Backpressure
- The job queue decouples due-time detection from execution: a burst of due jobs is detected and queued at scheduler speed and drained at worker speed.
- Workers only take messages when they have a free slot, so they are never overloaded.
- If the queue exceeds a depth limit, schedulers pause dispatching. Jobs stay `SCHEDULED` in the database: an overload shows up as lateness, not as lost jobs.
- Job submission only writes to the database and does not wait for dispatch or execution.

### State Distribution & Redundancy
- The database holds all durable state and is replicated, so the loss of one database node does not lose accepted jobs (replication setup TODO, see open question on distributed databases).
- Jobs are split into shares by a hash of `job_id`, not by due time, so jobs due at the same moment are spread over all schedulers instead of hitting one.
- The share of a crashed scheduler is taken over by another one, so no scheduler is a single point of failure.
- Per-partition queues avoid one hot queue at the cost of possible imbalance.

### Partial Failures, Consistency & Visibility
Safety (must hold under every fault above):
- An accepted job is never lost.
- A run is dispatched at most once per attempt (conditional `SCHEDULED → DISPATCHED`).
- At most one worker can commit a result per attempt (fencing).

Liveness (once the fault is over):
- A crashed or stalled worker's run is retried after its lease expires.
- A run that was dispatched but never claimed is dispatched again after the claim timeout.
- Jobs of a crashed scheduler fire again after takeover, late but not lost.

Visibility:
- Every node exports metrics: lateness (`dispatched_at - due_at`), queue depth, claims, lease expiries, rejected fences, takeovers.
- `run_events` gives the full history of every run, including which worker and scheduler acted.

### Extra Fault Tolerance in Timer Wheel Implementations
The wheel is in memory, so B needs additional mechanisms that A gets from the database:
- Share ownership is a lease. A scheduler that loses its lease (crash, partition, long pause) stops firing that share.
- A zombie scheduler that still fires after losing its lease cannot cause a duplicate: the conditional `SCHEDULED → DISPATCHED` write lets only one of the two schedulers dispatch each attempt.
- After takeover, the new owner loads the share from the database and fires overdue jobs immediately (catch-up).
- Recovery gap = lease timeout + reload time; jobs of that share are late during the gap. Measured and compared against A, which has no gap.
- Wheel timing uses the local clock of the scheduler, clocks are synced with NTP; lateness is still measured against the database clock.
