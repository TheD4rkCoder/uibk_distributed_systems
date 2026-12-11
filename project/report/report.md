# Distributed Task Scheduler: Polling vs. Timer Wheel

Team: Odin Albrecht (12405198), David Mairhofer (12425415), Maximillian Steindl (12413181), Maurits van Staalduinen (12408092)

This file is just containing notes for the final report.
CLARIFICATION: code and notes written with an LLM (Claude), reviewed and adjusted by us.

## Reminder for what our Project is

Scheduler for delayed, recurring and multi-step jobs on a pool of workers. Each job goes to exactly one worker;
crashed schedulers or workers must not lose jobs. We compare two ways of finding due jobs, everything else stays identical:

- **A, time-index polling:** schedulers query the database for due jobs every Δ. No scheduler state; lateness up to Δ; database load even when nothing is due.
- **B, timer wheel:** each scheduler keeps its share of jobs in memory and fires one bucket per tick. Lateness ~1 tick, no queries while waiting; wheel has to be rebuilt after a crash.

**RQ:** Under growing backlogs and bursty due times, how do A and B trade off lateness against database load, and how late are jobs when a scheduler crashes?

## Architecture

![Architecture: only the dashed part differs between A and B](figures/architecture.png){width=62%}

- **PostgreSQL:** all state (`jobs`, `runs`, `run_events`), the only clock (`now()`)
- **Scheduler:** client + worker API, loop every 0.5 s; keeps a ready list of runs it marked `DISPATCHED`
- **Workers:** long-poll `POST /next`, run the job, heartbeat, `POST /complete`; no database access

![Run states (CANCELLED from every non-final state not drawn)](figures/states.png){width=62%}

Every arrow is one conditional `UPDATE` plus a row in `run_events`. `/next` and every retry increment the run's fence.

## MS2: Decisions and Why

Task: Working baseline behavior, state handling, automated verification, and a reproducible environment

- **All state in PostgreSQL:** one source of truth and one clock; after a crash, jobs are picked up again by others.
- **Conditional writes** (`WHERE state = X AND fence = F`): if two schedulers race, the database applies one transition; no distributed lock.
- **Leases + heartbeats + fencing:** a paused worker loses its run after 10 s; its old fence is rejected afterwards, so it cannot commit a result.
- **A with `FOR UPDATE SKIP LOCKED`:** common in practice (Quartz, Oban, Airflow); several schedulers poll without blocking each other.
- **No message queue (changed from MS1):** workers long-poll the scheduler instead. Hand-out and claim are one write, one component less, and B only replaces the polling. R2 (queue layout) dropped.
- **Bounded ready list, workers pull when idle:** backpressure; on overload jobs wait in the database.
- **Workflow steps released by the scheduler loop:** avoids locking when two dependencies finish at the same time.
- **Python, FastAPI, HTTP/JSON; Docker Compose; Terraform on AWS:** simple deployment

## Tools to See What Happens

| Tool | Shows |
| :--- | :--- |
| `GET /jobs/{id}/history` | every transition with time, actor, fence |
| `GET /metrics` | runs per state, ready list, lateness p50/p99 |
| `docker compose logs -f worker` | run id, attempt, fence per worker |
| `docker compose exec db psql -U scheduler` | ad-hoc SQL on all state |

## Tests

13 end-to-end tests against the real containers; the test acts as the worker and can misbehave on purpose.
All pass locally and on AWS (~20 s, lease shortened to 2 s).

| Property | Checked |
| :--- | :--- |
| Exclusive hand-out | 3 workers at once never get the same run |
| Zombie safety | worker past its lease gets `stale` / `lost` |
| Retries | lease expiry and errors retried, then `FAILED` |
| Timing | delayed job dispatched < 1 s late; cron slots |
| Cancel, idempotency | cancel scheduled/running; same key = same job |
| Workflows | dependencies, cascading cancel, cycles rejected |

## Commands to try it out

```bash
cd code
./run_tests.sh                        # 13 tests on a fresh stack (wipes db)
docker compose up -d --build          # db, scheduler, 2 workers
WORKERS=4 docker compose up -d        # scale workers

API=localhost:8000; H='content-type: application/json'
curl -X POST $API/jobs -H "$H" -d '{"type":"sleep","payload":{"seconds":30}}'  # -> job_id
curl -X POST $API/jobs -H "$H" -d '{"type":"fail","max_attempts":2}'      # retry, FAILED
curl -X POST $API/jobs -H "$H" -d '{"type":"echo","cron":"*/5 * * * * *"}' # every 5 s
curl -X POST $API/workflows -H "$H" -d '{"steps":[{"name":"a","type":"echo"},
  {"name":"b","type":"sleep","depends_on":["a"]}]}'                       # b after a
curl -X POST $API/jobs/<id>/cancel

curl $API/jobs/<id>                   # runs incl. worker_id
curl $API/jobs/<id>/history           # every transition with actor + fence
curl $API/metrics                     # runs per state, lateness p50/p99
docker compose logs -f worker

# crash demo: kill the worker running the 30 s job; after the lease (10 s)
# another worker takes it over (history: "lease expired", higher fence)
docker kill <worker_id>               # worker_id from GET /jobs/<id>
docker pause <worker_id>              # or: pause > 10 s, then docker unpause

cd infra && ./deploy.sh test          # same on AWS, then: terraform destroy
```

More examples: `code/README.md`.