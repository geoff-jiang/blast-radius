"""Run many checks, a few at a time. Can be stopped and started again.

usage: batch.py SPECS RESULTS JOBS new
       batch.py SPECS RESULTS JOBS same PICKED ROLE

"new" runs every NAME.json under SPECS, the old version against the new one. "same" runs NAME.same.json, which
compares the old version with itself, in the order of RULES.md, until enough projects of each release pass.
Each finished run is noted in RESULTS/KIND.json. An unfinished one is left where it is and run again.
"""
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from draft import allowed
from freeze import PROJECTS, judge


class Runs:
    def __init__(self, specs, results, kind):
        self.specs, self.results, self.kind = Path(specs), Path(results), kind
        self.results.mkdir(parents=True, exist_ok=True)
        self.index, self.lock = self.results / f"{kind}.json", threading.Lock()
        self.finished = json.loads(self.index.read_text()) if self.index.exists() else {}

    def run(self, name):
        path = self.specs / (name + (".same.json" if self.kind == "same" else ".json"))
        started = time.time()
        done = subprocess.run(["blast-radius", "run", str(path), "--out", str(self.results / self.kind / name)],
                              capture_output=True, text=True)
        folder = done.stdout.rpartition("Results: ")[2].strip() if "Results: " in done.stdout else None
        run = {"exit_code": done.returncode, "seconds": round(time.time() - started), "results": folder,
               "error": None if folder else done.stderr.strip()[-500:],
               "attempts": self.finished.get(name, {}).get("attempts", 0) + 1}
        with self.lock:
            self.finished[name] = run
            self.index.write_text(json.dumps(self.finished, indent=1, sort_keys=True) + "\n")
        return run


def machine_failed(run):
    """Whether the disk filled up, which says something about this machine and not about the project."""
    if not run["results"]:
        return True
    sides = json.loads(Path(run["results"], "result.json").read_text())["sides"].values()
    return any(step["status"] == "disk_limit" for side in sides for step in [side["prepare"], *side["runs"]])


def repeat_failed(runs, jobs):
    """Once more, with at most two at a time so that they have more of the disk."""
    names = [name for name, run in runs.finished.items() if machine_failed(run) and run["attempts"] < 2]
    names.sort(key=lambda name: name.partition("/")[2])  # those of one release often need much disk, all of them
    with ThreadPoolExecutor(min(jobs, 2)) as threads:
        for name, run in zip(names, threads.map(runs.run, names)):
            print("again |", name, judge(run)[1] or "ok", flush=True)


def everything(runs, jobs):
    names = [str(path.relative_to(runs.specs)).removesuffix(".json") for path in sorted(runs.specs.glob("*/*.json"))
             if not path.name.endswith(".same.json")]
    with ThreadPoolExecutor(jobs) as threads:
        for name, run in zip(names, threads.map(lambda name: runs.finished.get(name) or runs.run(name), names)):
            print(name, run["seconds"], "s", run["error"] or "", flush=True)


def until_enough(runs, jobs, releases):
    """Take the next project of each release in turn, unless as many as needed have passed or are running."""
    drafts = json.loads((runs.specs / "drafts.json").read_text())
    waiting = {release["id"]: [f"{release['id']}/{project['name']}" for project in allowed(release)] for release in releases}
    waiting = {release: [name for name in names if name in drafts and not drafts[name]["problem"]]
               for release, names in waiting.items()}
    good = {release: 0 for release in waiting}
    for release, names in waiting.items():
        good[release] = sum(name in runs.finished and not judge(runs.finished[name])[1] for name in names)
        names[:] = [name for name in names if name not in runs.finished]
    turn, lock = list(waiting), threading.Lock()

    def work():
        while True:
            with lock:
                release = next((r for r in turn if waiting[r] and good[r] < PROJECTS), None)
                if not release:
                    return
                turn.append(turn.pop(turn.index(release)))
                name = waiting[release].pop(0)
                good[release] += 1  # it counts as good until it is not
            run = runs.run(name)
            problem = judge(run)[1]
            with lock:
                good[release] -= bool(problem)
                print(f"{sum(good.values())} | {name} {run['seconds']} s {problem or 'ok'}", flush=True)

    with ThreadPoolExecutor(jobs) as threads:
        for worker in [threads.submit(work) for _ in range(jobs)]:
            worker.result()


def main(specs, results, jobs, kind, picked=None, role=None):
    runs = Runs(specs, results, kind)
    if kind == "new":
        everything(runs, int(jobs))
        return repeat_failed(runs, int(jobs))
    releases = [release for release in json.loads(Path(picked).read_text()) if release["role"] == role]
    repeat_failed(runs, int(jobs))  # what an earlier batch left
    until_enough(runs, int(jobs), releases)
    repeat_failed(runs, int(jobs))


if __name__ == "__main__":
    main(*sys.argv[1:])
