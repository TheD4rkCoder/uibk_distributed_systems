# CLARIFICATION: this file was partially written with an LLM (Claude)
"""Worker: asks a scheduler for the next run (long poll), runs it and reports the result.

The worker never talks to the database. While a job runs, the main thread sends heartbeats
(a third of the lease, so one lost heartbeat does not expire the run). If the scheduler answers
'lost' the run was given to someone else, so the worker drops it without reporting anything.
One job at a time per worker, more parallelism = more worker containers.
"""

import os
import random
import socket
import threading
import time
from urllib.parse import urlsplit

import httpx

SCHEDULER_URLS = os.environ.get("SCHEDULER_URLS", "http://localhost:8000").split(",")
WORKER_ID = os.environ.get("WORKER_ID", socket.gethostname())

http = httpx.Client(timeout=5)


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} [{WORKER_ID}] {msg}", flush=True)


def scheduler_urls():
    """Every scheduler behind SCHEDULER_URLS, in random order. A name can stand for several schedulers:
    in compose "scheduler" resolves to all replicas, so scaled schedulers are found without a restart.
    On AWS SCHEDULER_URLS lists the scheduler VMs by IP. The random order spreads the calls of all
    workers over all schedulers."""
    urls = []
    for url in SCHEDULER_URLS:
        u = urlsplit(url)
        port = u.port or 80
        try:
            ips = {a[4][0] for a in socket.getaddrinfo(u.hostname, port, socket.AF_INET, socket.SOCK_STREAM)}
        except socket.gaierror:
            continue
        urls += [f"{u.scheme}://{ip}:{port}" for ip in ips]
    random.shuffle(urls)
    return urls


def call(path, body, retry_for=0.0):
    """POST to the first scheduler that answers (any scheduler can handle any call, approach A - MS1).
    An error status (5xx: the scheduler has no database, e.g. during a failover) counts as not answering.
    retry_for: keep trying all schedulers for that many seconds before giving up."""
    end = time.monotonic() + retry_for
    while True:
        for url in scheduler_urls():
            try:
                r = http.post(url + path, json=body)
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPError, ValueError):
                continue
        if time.monotonic() >= end:
            raise RuntimeError(f"no scheduler answered {path}")
        time.sleep(0.5)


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
        try:
            reply = call("/heartbeat", {"worker_id": WORKER_ID, "runs": [{"run_id": msg["run_id"], "fence": fence}]})
        except RuntimeError as e:  # keep running, the next heartbeat may get through before the lease ends
            log(f"run {msg['run_id']}: {e}")
            continue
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
    # a database failover takes ~12 s: keep trying for a few leases, after that the run is retried anyway
    try:
        reply = call("/complete", body, retry_for=3 * lease_s)
    except RuntimeError as e:
        log(f"run {msg['run_id']}: result lost ({e}), the run is retried after its lease expired")
        return
    log(f"run {msg['run_id']} attempt {msg['attempt']}: {'ok' if body['succeeded'] else body['error']} -> {reply['status']}")


def next_run():
    """Long-poll the schedulers in turn until one hands out a run.
    Sleep only after every scheduler failed: sleeping after each failed one cost ~1 s per poll whenever a
    dead scheduler came first (measured on AWS: lateness grew to 17 s after killing one of two schedulers)."""
    while True:
        urls = scheduler_urls()
        if not urls:
            log("no scheduler resolvable")
        reached = False
        for url in urls:
            try:
                r = http.post(url + "/next", json={"worker_id": WORKER_ID}, timeout=60)
                r.raise_for_status()
                run = r.json()
            except (httpx.HTTPError, ValueError) as e:
                log(f"{url} not reachable: {e}")
                continue
            reached = True
            if run["status"] == "ok":
                return run
        if not reached:
            time.sleep(1)


def main():
    log(f"started, schedulers {SCHEDULER_URLS}")
    while True:
        run = next_run()
        log(f"run {run['run_id']} ({run['type']}) started, fence {run['fence']}")
        execute(run, run["fence"], run["lease_s"])


if __name__ == "__main__":
    main()
