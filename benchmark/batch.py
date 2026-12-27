"""Run every spec under a folder that has no finished run yet, a few at a time. Can be stopped and started again.

usage: batch.py SPECS RESULTS JOBS same|new

"same" runs the NAME.same.json specs, which compare the old version with itself.
Each finished run is noted in RESULTS/KIND.json. An unfinished one is left where it is and run again.
"""
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def main(specs, results, jobs, kind):
    specs, results = Path(specs), Path(results)
    results.mkdir(parents=True, exist_ok=True)
    index, lock = results / f"{kind}.json", threading.Lock()
    finished = json.loads(index.read_text()) if index.exists() else {}

    def run(path):
        name = str(path.relative_to(specs)).removesuffix(".json").removesuffix(".same")
        if name in finished:
            return
        started = time.time()
        done = subprocess.run(["blast-radius", "run", str(path), "--out", str(results / kind / name)],
                              capture_output=True, text=True)
        folder = done.stdout.rpartition("Results: ")[2].strip() if "Results: " in done.stdout else None
        with lock:
            finished[name] = {"exit_code": done.returncode, "seconds": round(time.time() - started), "results": folder,
                              "error": None if folder else done.stderr.strip()[-500:]}
            index.write_text(json.dumps(finished, indent=1, sort_keys=True) + "\n")
            print(f"{len(finished)}: {name} {finished[name]['seconds']} s {finished[name]['error'] or ''}", flush=True)

    paths = [path for path in sorted(specs.glob("*/*.json")) if path.name.endswith(".same.json") == (kind == "same")]
    with ThreadPoolExecutor(int(jobs)) as threads:
        list(threads.map(run, paths))


if __name__ == "__main__":
    main(*sys.argv[1:])
