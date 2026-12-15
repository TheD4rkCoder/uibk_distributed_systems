# CLARIFICATION: this file was written with an LLM (Claude)
"""Failover experiment: submit jobs at a fixed rate through lb, inject a fault (shell command) at --at seconds,
keep submitting, then check that every acknowledged job still ran. Writes a CSV per submit and prints a summary.

  python experiments/failover.py --fault "docker kill code-db1-1" --out results/kill_primary.csv

Only the standard library, runs on the host against http://localhost:8000.
"""

import argparse
import csv
import json
import subprocess
import threading
import time
import urllib.request

p = argparse.ArgumentParser()
p.add_argument("--api", default="http://localhost:8000")
p.add_argument("--rate", type=float, default=10, help="submits per second")
p.add_argument("--duration", type=float, default=60, help="seconds of submitting")
p.add_argument("--at", type=float, default=15, help="seconds after start to run --fault")
p.add_argument("--fault", required=True, help="shell command that injects the fault")
p.add_argument("--settle", type=float, default=60, help="max seconds to wait for all acknowledged jobs to finish")
p.add_argument("--out", required=True)
a = p.parse_args()


def post(path, body, timeout=3):
    req = urllib.request.Request(a.api + path, json.dumps(body).encode(), {"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def get(path, timeout=3):
    with urllib.request.urlopen(a.api + path, timeout=timeout) as r:
        return json.load(r)


rows, lock = [], threading.Lock()
start = time.monotonic()


def submit(i):
    t = time.monotonic() - start
    try:
        # idempotency key: a client retry after a timeout would not create a duplicate
        job = post("/jobs", {"type": "echo", "payload": {"i": i}, "idempotency_key": f"{a.out}-{start}-{i}"})["job_id"]
        ok, err = True, ""
    except Exception as e:
        job, ok, err = None, False, type(e).__name__
    with lock:
        rows.append({"i": i, "t": round(t, 3), "latency": round(time.monotonic() - start - t, 3), "ok": ok, "job_id": job, "error": err})


threads, fault_done, i = [], False, 0
while (now := time.monotonic() - start) < a.duration:
    if not fault_done and now >= a.at:
        print(f"{now:6.1f}s fault: {a.fault}", flush=True)
        subprocess.run(a.fault, shell=True, check=False)
        fault_done = True
    th = threading.Thread(target=submit, args=(i,))  # one thread per submit, a slow one does not block the rate
    th.start()
    threads.append(th)
    i += 1
    time.sleep(max(0, i / a.rate - (time.monotonic() - start)))
for th in threads:
    th.join()
rows.sort(key=lambda r: r["i"])

# every acknowledged job must finish (the safety goal: an accepted job is never lost)
acked = [r for r in rows if r["ok"]]
end = time.monotonic() + a.settle
pending = {r["job_id"] for r in acked}
while pending and time.monotonic() < end:
    for job in list(pending):
        try:
            if get(f"/jobs/{job}")["runs"][0]["state"] == "SUCCEEDED":
                pending.discard(job)
        except Exception:
            pass
    time.sleep(1)

with open(a.out, "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(rows)

failed = [r for r in rows if not r["ok"]]
gap = (max(r["t"] for r in failed) - min(r["t"] for r in failed)) if failed else 0
print(f"submits {len(rows)}, acknowledged {len(acked)}, failed {len(failed)}, "
      f"failure window {gap:.1f}s, max latency {max(r['latency'] for r in rows):.1f}s")
print(f"acknowledged but not SUCCEEDED after {a.settle:.0f}s: {len(pending)} {sorted(pending)[:10]}")
