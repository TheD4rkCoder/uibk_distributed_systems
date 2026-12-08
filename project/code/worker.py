# CLARIFICATION: this file was partially written with an LLM (Claude)
"""Worker: asks a scheduler for the next run (long poll), runs it and reports the result.

The worker never talks to the database. While a job runs, the main thread sends heartbeats
(a third of the lease, so one lost heartbeat does not expire the run). If the scheduler answers
'lost' the run was given to someone else, so the worker drops it without reporting anything.
One job at a time per worker, more parallelism = more worker containers.
"""

import itertools
import os
import socket
import threading
import time

import httpx

SCHEDULER_URLS = os.environ.get("SCHEDULER_URLS", "http://localhost:8000").split(",")
WORKER_ID = os.environ.get("WORKER_ID", socket.gethostname())

http = httpx.Client(timeout=5)


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} [{WORKER_ID}] {msg}", flush=True)


def call(path, body):
    """POST to the first scheduler that answers (any scheduler can handle any call, approach A - MS1)."""
    for url in SCHEDULER_URLS:
        try:
            return http.post(url + path, json=body).json()
        except httpx.HTTPError:
            continue
    raise RuntimeError("no scheduler reachable")


# ---------- job types ----------
# every job gets its payload and a stop event (set on cancel / lost lease / timeout)

class Cancelled(Exception):
    pass


def job_sleep(payload, stop):
    if stop.wait(payload.get("seconds", 1)):
        raise Cancelled("stopped")
    return {"slept": payload.get("seconds", 1)}


def job_echo(payload, stop):
    return payload


def job_fail(payload, stop):
    raise RuntimeError(payload.get("message", "failed on purpose"))


JOBS = {"sleep": job_sleep, "echo": job_echo, "fail": job_fail}


# ---------- main loop ----------

def execute(msg, fence, lease_s):
    stop = threading.Event()
    outcome = {}

    def target():
        try:
            outcome["result"] = JOBS[msg["type"]](msg["payload"], stop)
        except KeyError:
            outcome["error"] = f"unknown job type {msg['type']}"
        except Exception as e:
            outcome["error"] = str(e)

    t = threading.Thread(target=target, daemon=True)
    t.start()
    started = time.monotonic()
    while t.is_alive():
        t.join(lease_s / 3)
        if not t.is_alive():
            break
        if time.monotonic() - started > msg["timeout_s"]:
            stop.set()
            outcome = {"error": "timeout"}
            break
        reply = call("/heartbeat", {"worker_id": WORKER_ID, "runs": [{"run_id": msg["run_id"], "fence": fence}]})
        status = reply.get(str(msg["run_id"]))
        if status == "lost":
            stop.set()
            log(f"run {msg['run_id']} lost (lease expired), dropping it")
            return
        if status == "cancel_requested":
            stop.set()

    body = {"worker_id": WORKER_ID, "run_id": msg["run_id"], "fence": fence}
    if "error" in outcome:
        body |= {"succeeded": False, "error": outcome["error"]}
    else:
        body |= {"succeeded": True, "result": outcome.get("result")}
    reply = call("/complete", body)
    log(f"run {msg['run_id']} attempt {msg['attempt']}: {'ok' if body['succeeded'] else body['error']} -> {reply['status']}")


def next_run():
    """Long-poll the schedulers in turn until one hands out a run."""
    for url in itertools.cycle(SCHEDULER_URLS):
        try:
            run = http.post(url + "/next", json={"worker_id": WORKER_ID}, timeout=60).json()
        except httpx.HTTPError as e:
            log(f"{url} not reachable: {e}")
            time.sleep(1)
            continue
        if run["status"] == "ok":
            return run


def main():
    log(f"started, schedulers {SCHEDULER_URLS}")
    while True:
        run = next_run()
        log(f"run {run['run_id']} ({run['type']}) started, fence {run['fence']}")
        execute(run, run["fence"], run["lease_s"])


if __name__ == "__main__":
    main()
