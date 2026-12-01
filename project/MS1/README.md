# MS1
## Team Members | Matriculation Nr.: [TODO: Fill in Mat. Nr.]
- Odin Albrecht | 12405198
- David Mairhofer |
- Maximillian Steindl |
- Maurits van Staalduinen | 12408092



## Initial Problem
**Distributed Task Scheduler & Job Queue** \
The problem which we intend to resolve is a Task Scheduler and Job queue, with the corresponding issues of executing delayed, recurring, and multi-step jobs across a pool of workers requiring accurate timing, exclusive work assignment, and safe recovery when schedulers or workers crash or stall mid-task.

## State-of-the-art Exploration | Concrete Research Plan Comparing two Approaches

The main objective of schedulers is to determine when a job is due.


| | Time-index polling | Timer wheel |
| :--- | :--- | :--- |
| Idea | jobs live in a store indexed by `due_at`, schedulers repeatedly query `due_at <= now()` | jobs live in memory in a ring of time buckets, a ticker advances one slot per tick and fires it |
| Insert | O(log n) index write | O(1) |
| Find due | O(log n + k) per poll, also when nothing is due | O(1) per tick (amortized, hierarchical cascade) |
| Lateness | uniform in [0, Δ] + query time (Δ = poll interval) | ≤ 1 tick |
| Store load | ∝ schedulers × poll rate, independent of job count | none while waiting, state is in memory |
| Coordination | row locks / `SKIP LOCKED` per poll | single owner per wheel |
| Durability | store is durable, schedulers stateless | in memory, lost on crash unless backed by a log/store |
| Failover | trivial, other schedulers keep polling | new owner must rebuild the wheel before firing |

### Time Index Polling
Jobs are rows/entries keyed by their due time. Schedulers poll periodically, e.g. in SQL:

```sql
SELECT id FROM jobs
WHERE state = 'SCHEDULED' AND due_at <= now()
ORDER BY due_at
LIMIT 100
FOR UPDATE SKIP LOCKED;
```

then mark the rows as claimed and hand them to a queue or worker in the same transaction.

Strengths:
- Store is the single source of truth, schedulers are stateless and interchangeable.
- Crash of a scheduler needs no recovery, uncommitted claims are released by the store.
- Backlog size is bounded by disk, not RAM.
- One clock (the store's `now()`), so scheduler clock skew does not matter.

Weaknesses:
- Precision bounded by the poll interval Δ, a shorter Δ means more queries.
- Queries also run when nothing is due (wasted load).
- Index and lock contention grows with the number of schedulers and the backlog.
- Bursts (many jobs due in the same second) are drained in `LIMIT`-sized batches, so lateness grows with burst size.

#### Currently Implemented by
> Netflix: dyno-queues (used by Conductor), Redis sorted set per shard with score = delivery time, consumers poll the range `[0, now]` and move items to an unacked set with a timeout. \
> Meta: FOQS, priority queue on sharded MySQL, items have a `deliver_after` time and priority, a prefetcher polls the ready index of each shard, items are leased to consumers and redelivered after the lease expires. \
> Dropbox: ATF (Async Task Framework), tasks stored in Edgestore with their scheduled time, store consumers poll for due tasks and push them to Kafka, executors heartbeat and report status. \
> Airbnb: Dynein, scheduled jobs stored in DynamoDB partitioned by time, schedulers poll their partitions for due jobs and push them to SQS; short delays go straight to SQS delay queues.

Open-source examples:
- Quartz JDBC JobStore: `NEXT_FIRE_TIME` column, cluster nodes poll and take a DB row lock.
- Sidekiq: scheduled and retry jobs in a Redis sorted set, polled every few seconds.
- Airflow 2 HA scheduler, Oban, River, que: PostgreSQL `FOR UPDATE SKIP LOCKED` so multiple schedulers poll without blocking each other.

### Timer Wheel
Introduced by Varghese & Lauck (1987), "Hashed and Hierarchical Timing Wheels".

A ring of `S` slots of width `t` (the tick). A job due at time `T` goes into slot `(T / t) mod S`, a pointer advances one slot per tick and fires everything in the current slot.
- **Hashed wheel**: jobs further away than `S · t` stay in the slot with a remaining-rounds counter.
- **Hierarchical wheel**: several wheels with coarser ticks (like seconds/minutes/hours), jobs cascade down to finer wheels as their time approaches.

Strengths:
- O(1) insert, cancel and fire, independent of the number of pending jobs.
- Precision ≈ tick size, no polling of an external store.
- Bursts in one slot are fired together.

Weaknesses:
- State is in memory: bounded by RAM and lost on crash unless persisted separately.
- One owner per wheel, scaling requires partitioning jobs across wheels.
- Failover needs a rebuild of the wheel from durable state before jobs can fire again.
- Relies on the local clock of the owner.

#### Currently Implemented by
> Apache Kafka: request purgatory (delayed produce/fetch requests), hierarchical timing wheels, a `DelayQueue` of non-empty buckets advances the clock so empty ticks cost nothing. \
> Netty: `HashedWheelTimer`, hashed wheel for large numbers of IO and connection timeouts. \
> Linux kernel: timer wheel for kernel timers, reworked in 4.8 to non-cascading levels (trading precision of far timers for cheaper inserts).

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

Omit Scheduler in Index Polling (with and without implementation comparison) Contention?

Sceduler receives Worker Heartbeat for Dead/Dying workers



## Interface 


## State Model


## Availability/Resilience Goals

### Extra Fault Tolerance in Timer Wheel Implementations
