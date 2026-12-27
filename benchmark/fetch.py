"""Save what PyPI says about the most downloaded packages, once, so that every later step reads the same data.

usage: fetch.py OUT
"""
import json
import sys
from concurrent.futures import ThreadPoolExecutor

from blast_radius.dependents import TOP_PACKAGES, UNREADABLE, WORKERS, fetch_json
from blast_radius.runner import normalize


def read(numbered):
    rank, row = numbered
    try:
        package = fetch_json(f"https://pypi.org/pypi/{row['project']}/json")
    except UNREADABLE:
        return None
    info = package["info"]
    return {"name": normalize(row["project"]), "rank": rank, "requires_dist": info["requires_dist"],
            "links": info["project_urls"],
            "releases": {version: [{"uploaded": file["upload_time_iso_8601"], "name": file["filename"],
                                    "yanked": file["yanked"]} for file in files]
                         for version, files in package["releases"].items() if files}}


def main(out):
    listed = fetch_json(TOP_PACKAGES)
    with ThreadPoolExecutor(WORKERS) as pool, open(out, "w") as lines:
        found = [package for package in pool.map(read, enumerate(listed["rows"], 1)) if package]
        for package in found:
            lines.write(json.dumps(package) + "\n")
    print(f"list of {listed['last_update']}: saved {len(found)} of {len(listed['rows'])} packages")


if __name__ == "__main__":
    main(*sys.argv[1:])
