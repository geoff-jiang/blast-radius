"""Take the first projects of each release that pass the same-version check, and say why others did not.

usage: freeze.py PICKED ROLE SPECS RESULTS OUT

Reads only results of the old version compared with itself. Writes OUT/testset.json, OUT/tried.json,
OUT/releases.jsonl and OUT/specs/.
"""
import json
import shutil
import sys
from pathlib import Path

from blast_radius import labels
from draft import allowed

PROJECTS = 10
MIN_PASSING = 5
MIN_SHARE = 0.5


def judge(run):
    """Returns (what the same-version check found, why the project cannot be used or None)."""
    if not run["results"]:
        return {}, "the run failed: " + (run["error"] or "no reason given").splitlines()[-1][:200]
    result, tests = labels.load(run["results"])
    verdict = labels.label(result, tests)
    side = result["sides"]["old"]
    found = {"label": verdict["label"], "reason": verdict["reason"], "seconds": run["seconds"], "counts": None}
    if side["prepare"]["status"] != "ok":
        return found, f"installing: {side['prepare']['status']}"
    # The first run of the first side. The other side is the same version again.
    first = side["runs"][0]
    found["counts"] = first["counts"]
    if first["status"] != "completed":
        return found, f"its tests: {first['status']}"
    passed, ran = first["counts"]["passed"], sum(first["counts"][kind] for kind in ("passed", "failed", "error"))
    if passed < MIN_PASSING:
        return found, f"only {passed} tests pass"
    if passed < MIN_SHARE * ran:
        return found, f"only {passed} of {ran} tests pass"
    return found, None


def main(picked, role, specs, results, out):
    out, specs = Path(out), Path(specs)
    drafts = json.loads((specs / "drafts.json").read_text())
    runs = json.loads(Path(results, "same.json").read_text())
    chosen, tried, releases = [], {}, []
    for release in json.loads(Path(picked).read_text()):
        if release["role"] != role:
            continue
        releases.append({**release, "projects": [[p["name"], p["version"], p.get("allows_old") and p.get("allows_new")]
                                                 for p in release["projects"]]})
        taken = 0
        for place, project in enumerate(allowed(release)):
            name = f"{release['id']}/{project['name']}"
            if taken == PROJECTS or name not in drafts:
                break
            problem, found = drafts[name]["problem"], {}
            if not problem and name not in runs:
                break  # a later one must not take the place of one that has not been tried
            if not problem:
                found, problem = judge(runs[name])
            tried[name] = {"place": place, "version": project["version"], "problem": problem, **found}
            if not problem:
                taken += 1
                chosen.append({"id": name, "release": release["id"], "project": project["name"],
                               "version": project["version"], "rank": project["rank"], "tests_passing": found["counts"]["passed"]})
                target = out / "specs" / f"{name}.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(specs / f"{name}.json", target)
        print(f"{release['id']}: {taken} projects")
    out.mkdir(parents=True, exist_ok=True)
    (out / "testset.json").write_text(json.dumps(chosen, indent=1) + "\n")
    (out / "tried.json").write_text(json.dumps(tried, indent=1) + "\n")
    # One line for each release. Each project has its version on that day and whether its limits allow both versions.
    (out / "releases.jsonl").write_text("".join(json.dumps(release) + "\n" for release in releases))
    print(f"{len(chosen)} projects from {len(tried)} tried")


if __name__ == "__main__":
    main(*sys.argv[1:])
