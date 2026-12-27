"""Check many projects at the same time.

Each check is a `blast-radius run` in a process of its own, so one that crashes
takes nothing else with it. The checks wait in a queue: in this process, or in
Redis (redis_queue.py) so that workers on several machines can share them.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .behavior import printable
from .sandbox import work_directory
from .spec import Limits, dump_spec

# Import this copy of the package and nothing else from its folder.
START = ("import sys; sys.path.insert(0, sys.argv.pop(1)); import blast_radius; del sys.path[0]; "
         "from blast_radius.cli import main; sys.exit(main())")
STOP_SECONDS = 120  # for a check to remove its containers
RENEW_SECONDS = 10


@dataclass
class Taken:
    """A check that this process has taken from the queue."""
    job: dict
    waited: float  # seconds in the queue
    ticket: tuple = ()  # what the queue needs to recognize it


class LocalQueue:
    """The checks of one batch, for the workers of this process."""

    def __init__(self, jobs):
        self.waiting = deque(jobs)
        self.results = {}
        self.started = time.monotonic()

    def take(self, slot):
        try:
            return Taken(self.waiting.popleft(), time.monotonic() - self.started)
        except IndexError:
            return None

    def renew(self, taken):
        return True

    def finish(self, taken, result):
        self.results[taken.job["id"]] = result

    def give_back(self, taken):
        self.waiting.appendleft(taken.job)


def make_jobs(specs, repeats, confirm, fresh=False):
    return [{"id": f"{number:04}", "spec": dump_spec(spec), "repeats": repeats, "confirm": confirm, "fresh": fresh}
            for number, spec in enumerate(specs, 1)]


def capacity(limits):
    """How many checks fit on this machine if each uses all that its limits allow."""
    memory_mb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    return max(1, min(int(cpus // max(each.cpus for each in limits)),
                      int(memory_mb // max(each.memory_mb for each in limits))))


def check(job, out, ca_bundle, keep_going):
    """Run one check in a process of its own. Returns its result, or None if it was called off."""
    started = time.monotonic()
    result = {"worker": socket.gethostname(), "label": None}
    with work_directory() as tmp:
        spec, answer, log = (Path(tmp, name) for name in ("spec.json", "answer.json", "log"))
        spec.write_text(json.dumps(job["spec"]))
        command = [sys.executable, "-IBc", START, str(Path(__file__).resolve().parent.parent),
                   *(["--ca-bundle", ca_bundle] if ca_bundle else []),
                   "run", str(spec), "--json", "--out", str(Path(out).resolve()),
                   "--repeats", str(job["repeats"]), "--confirm", str(job["confirm"]),
                   "--queued", str(job.get("queued", 0)), *(["--fresh"] if job.get("fresh") else [])]
        with open(answer, "wb") as stdout, open(log, "wb") as stderr:
            # In a session of its own, so that Ctrl-C reaches it once, from us.
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       start_new_session=True)
        try:
            while process.poll() is None:
                if not keep_going():
                    return None
                try:
                    process.wait(1)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            end(process)
        result["seconds"] = round(time.monotonic() - started, 2)
        lines = log.read_text(errors="replace").strip().splitlines()
        if warnings := [line for line in lines if line.startswith("- could not send timings")]:
            result["warning"] = printable(warnings[-1].removeprefix("- "))[:500]
        try:
            said = json.loads(answer.read_text())
            verdict = said["verdict"]
            result.update(results=said["results"], **{key: verdict[key] for key in ("label", "reason", "summary")})
        except (ValueError, KeyError, TypeError):
            result["error"] = printable(lines[-1].removeprefix("error: "))[:500] if lines and process.returncode == 2 \
                else f"the check stopped unexpectedly (exit code {process.returncode})"
    return result


def end(process):
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class Pool:
    """Threads that each take one check at a time from the queue."""

    def __init__(self, queue, workers, out, ca_bundle=None, progress=lambda message: None):
        self.queue, self.out, self.ca_bundle, self.progress = queue, out, ca_bundle, progress
        self.stopping = threading.Event()
        self.failure = None
        self.threads = [threading.Thread(target=self._work, args=(slot,), daemon=True) for slot in range(workers)]

    def __enter__(self):
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        for thread in self.threads:
            thread.join()

    def busy(self):
        return any(thread.is_alive() for thread in self.threads)

    def _work(self, slot):
        try:
            while not self.stopping.is_set():
                taken = self.queue.take(slot)
                if taken is None:
                    return
                if taken.job:
                    self._check(taken)
        except Exception as exc:  # noqa: BLE001 - the main thread reports it
            self.failure = self.failure or exc
            self.stopping.set()

    def _check(self, taken):
        name = taken.job["spec"]["dependent"]["name"]
        renewed = time.monotonic()
        ours = True

        def keep_going():
            nonlocal renewed, ours
            if time.monotonic() - renewed >= RENEW_SECONDS:
                renewed = time.monotonic()
                ours = self.queue.renew(taken)
            return ours and not self.stopping.is_set()

        self.progress(f"{name}: started")
        result = check({**taken.job, "queued": round(taken.waited, 2)}, self.out, self.ca_bundle, keep_going)
        if result is not None:
            result["waited_seconds"] = round(taken.waited, 2)
            self.queue.finish(taken, result)
            self.progress(f"{name}: {result['label'] or 'error'} in {result['seconds']:.0f}s")
            if "warning" in result:
                self.progress(f"{name}: {result['warning']}")
        elif ours:
            self.queue.give_back(taken)
        else:
            self.progress(f"{name}: called off")


def run_local(jobs, workers, out, ca_bundle=None, progress=lambda message: None, done=lambda job, result: None):
    """Run every job here. Returns the results by job id."""
    queue = LocalQueue(jobs)
    names = {job["id"]: job for job in jobs}
    told = set()

    def tell():
        for key in [key for key in list(queue.results) if key not in told]:
            told.add(key)
            done(names[key], queue.results[key])

    with Pool(queue, min(workers, len(jobs)), out, ca_bundle, progress) as pool:
        while pool.busy():
            time.sleep(0.2)
            tell()
    if pool.failure:
        raise pool.failure
    tell()
    return queue.results


def run_shared(queue, jobs, progress=lambda message: None, done=lambda job, result: None, patience=30):
    """Hand every job to the workers of a RedisQueue, and wait. Returns the results by job id."""
    names = {job["id"]: job for job in jobs}
    results = {}
    batch = queue.submit(jobs)
    lonely_since = time.monotonic()
    try:
        while len(results) < len(jobs):
            for key, result in queue.collect(batch, results.keys()).items():
                results[key] = result
                done(names[key], result)
            if lonely_since is not None:
                if queue.workers():
                    lonely_since = None
                elif time.monotonic() - lonely_since > patience:
                    progress("no worker is connected yet. Start one with: blast-radius worker")
                    lonely_since = None
            time.sleep(0.5)
    finally:
        queue.close_batch(batch)
    return results


def summarize(jobs, results, started, seconds, workers):
    """The contents of batch.json."""
    checks = [{"dependent": job["spec"]["dependent"]["name"],
               "library": job["spec"]["library"]["name"], **results[job["id"]]} for job in jobs]
    finished = sum(check["label"] is not None for check in checks)
    return {
        "started": started.isoformat(timespec="seconds"),
        "seconds": round(seconds, 2),
        "workers": workers,
        "projects": len(jobs),
        "finished": finished,
        "projects_per_hour": round(finished * 3600 / seconds, 1) if seconds else None,
        "labels": dict(Counter(check["label"] or "error" for check in checks)),
        "checks": checks,
    }


def save_summary(out, summary):
    """Save it under a new name. Returns the path."""
    Path(out).mkdir(parents=True, exist_ok=True)
    path = Path(out, f"batch-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}.json")
    path.write_text(json.dumps(summary, indent=2) + "\n")
    return path


def default_workers(specs=None):
    return capacity([spec.limits for spec in specs] if specs else [Limits()])
