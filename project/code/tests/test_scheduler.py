# CLARIFICATION: this file was written with an LLM (Claude)
"""End-to-end tests against a running stack (db, scheduler) WITHOUT workers.
The test itself plays the worker: it calls next / heartbeat / complete.
Run with ./run_tests.sh, which starts the stack with short timeouts (LEASE_S = LONG_POLL_S = 2).
"""

import os
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

API = httpx.Client(base_url=os.environ.get("API_URL", "http://localhost:8000"), timeout=10)


def submit(**job):
    r = API.post("/jobs", json={"type": "echo", **job})
    assert r.status_code == 200, r.text
    return r.json()["job_id"]


def runs(job_id):
    return API.get(f"/jobs/{job_id}").json()["runs"]


def take(job_id, worker="w1", timeout=10):
    """Ask for runs until one of job_id is handed out. Runs of other jobs we get here are simply
    never finished, their lease expires and they are retried."""
    end = time.time() + timeout
    while time.time() < end:
        run = API.post("/next", json={"worker_id": worker}).json()
        if run["status"] == "ok" and run["job_id"] == job_id:
            return run
    pytest.fail(f"job {job_id} not handed out within {timeout}s")


def heartbeat(run, worker="w1"):
    r = API.post("/heartbeat", json={"worker_id": worker, "runs": [{"run_id": run["run_id"], "fence": run["fence"]}]})
    return r.json()[str(run["run_id"])]


def complete(run, ok=True, worker="w1"):
    body = {"worker_id": worker, "run_id": run["run_id"], "fence": run["fence"], "succeeded": ok}
    body |= {"result": {"x": 1}} if ok else {"error": "boom"}
    return API.post("/complete", json=body).json()["status"]


def wait_state(job_id, state, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if runs(job_id)[0]["state"] == state:
            return
        time.sleep(0.2)
    pytest.fail(f"job {job_id} not {state} after {timeout}s, is {runs(job_id)[0]['state']}")


# ---------- basic path ----------

def test_one_shot_job_runs_to_success():
    job = submit(payload={"hello": "world"})
    run = take(job)
    assert run["payload"] == {"hello": "world"}
    assert complete(run) == "ok"
    assert runs(job)[0]["state"] == "SUCCEEDED"
    states = [e["new_state"] for e in API.get(f"/jobs/{job}/history").json()]
    assert states == ["SCHEDULED", "DISPATCHED", "RUNNING", "SUCCEEDED"]


def test_delayed_job_is_dispatched_close_to_due_time():
    due = datetime.now(timezone.utc) + timedelta(seconds=2)
    job = submit(run_at=due.isoformat())
    run = take(job)
    lateness = (datetime.fromisoformat(run["dispatched_at"]) - datetime.fromisoformat(run["due_at"])).total_seconds()
    assert 0 <= lateness < 1.0  # poll interval is 0.5 s
    complete(run)


def test_run_stays_scheduled_while_no_worker_waits():
    """Schedulers only take due runs for waiting workers, so no run is parked at a scheduler nobody asks."""
    job = submit()
    time.sleep(1.5)  # three poll intervals, no /next call in the meantime
    assert runs(job)[0]["state"] == "SCHEDULED"
    complete(take(job))


def test_same_idempotency_key_gives_same_job():
    a = submit(idempotency_key="order-42")
    b = submit(idempotency_key="order-42")
    assert a == b
    assert len(runs(a)) == 1


# ---------- exclusive assignment & fencing ----------

def test_no_run_is_handed_out_twice():
    """Three workers ask for work at the same time, every run goes to exactly one of them."""
    jobs = {submit() for _ in range(10)}
    handed_out = []  # (worker, run)

    def ask(worker):
        run = API.post("/next", json={"worker_id": worker}).json()
        if run["status"] == "ok":
            handed_out.append((worker, run))

    while jobs - {run["job_id"] for _, run in handed_out}:
        threads = [threading.Thread(target=ask, args=(f"w{i}",)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    ids = [run["run_id"] for _, run in handed_out]
    assert len(ids) == len(set(ids))
    for worker, run in handed_out:
        complete(run, worker=worker)


def test_expired_lease_is_retried_and_zombie_cannot_commit():
    job = submit(backoff_s=0.1)
    old = take(job, worker="zombie")
    # no heartbeats -> lease (2 s) expires -> retried as attempt 2
    new = take(job, worker="w2")
    assert new["attempt"] == 2
    assert new["fence"] > old["fence"]
    # the zombie wakes up and tries to commit its old result: rejected
    assert complete(old, worker="zombie") == "stale"
    assert heartbeat(old, worker="zombie") == "lost"
    assert complete(new, worker="w2") == "ok"
    assert runs(job)[0]["state"] == "SUCCEEDED"


def test_heartbeat_keeps_the_lease():
    job = submit()
    run = take(job)
    for _ in range(4):  # 4 s total, lease is 2 s
        time.sleep(1)
        assert heartbeat(run) == "ok"
    assert complete(run) == "ok"


# ---------- retries ----------

def test_failing_job_is_retried_then_failed():
    job = submit(max_attempts=2, backoff_s=0.1)
    for attempt in (1, 2):
        run = take(job)
        assert run["attempt"] == attempt
        assert complete(run, ok=False) == "ok"
    assert runs(job)[0]["state"] == "FAILED"


# ---------- cancel ----------

def test_cancel_scheduled_job():
    job = submit(run_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    assert API.post(f"/jobs/{job}/cancel").json()["status"] == "accepted"
    assert runs(job)[0]["state"] == "CANCELLED"
    assert API.post(f"/jobs/{job}/cancel").json()["status"] == "already finished"


def test_cancel_running_job_via_heartbeat():
    job = submit()
    run = take(job)
    API.post(f"/jobs/{job}/cancel")
    assert heartbeat(run) == "cancel_requested"
    complete(run, ok=False)  # worker stops and reports
    assert runs(job)[0]["state"] == "CANCELLED"


# ---------- recurring ----------

def test_recurring_job_creates_next_runs():
    job = submit(cron="* * * * * *")  # every second
    first = take(job)
    complete(first)
    second = take(job)
    assert second["run_id"] != first["run_id"]
    complete(second)
    API.post(f"/jobs/{job}/cancel")
    time.sleep(1.5)
    assert not any(r["state"] in ("SCHEDULED", "DISPATCHED") for r in runs(job))  # no new slots after the cancel


# ---------- workflows ----------

def test_workflow_step_waits_for_dependency():
    wf = API.post("/workflows", json={"steps": [
        {"name": "a", "type": "echo"},
        {"name": "b", "type": "echo", "depends_on": ["a"]},
    ]}).json()["steps"]
    assert runs(wf["b"])[0]["state"] == "WAITING"
    complete(take(wf["a"]))
    complete(take(wf["b"]))  # only handed out after a succeeded
    assert runs(wf["b"])[0]["state"] == "SUCCEEDED"


def test_workflow_failed_step_cancels_dependents():
    wf = API.post("/workflows", json={"steps": [
        {"name": "a", "type": "fail", "max_attempts": 1},
        {"name": "b", "type": "echo", "depends_on": ["a"]},
        {"name": "c", "type": "echo", "depends_on": ["b"]},
    ]}).json()["steps"]
    complete(take(wf["a"]), ok=False)
    wait_state(wf["b"], "CANCELLED")
    wait_state(wf["c"], "CANCELLED")


def test_workflow_with_cycle_is_rejected():
    r = API.post("/workflows", json={"steps": [
        {"name": "a", "type": "echo", "depends_on": ["b"]},
        {"name": "b", "type": "echo", "depends_on": ["a"]},
    ]})
    assert r.status_code == 400
