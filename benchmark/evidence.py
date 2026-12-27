"""Collect what each project did about a release in the year after it, for a person to judge.

usage: evidence.py SPECS PACKAGES OUT NAME...     NAME is RELEASE/PROJECT, as batch.py calls it

Compares the source that is tested with the project's last version within a year, and keeps the changed
lines that mention the library. It reads published files only, and no test result.
"""
import difflib
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pick
from blast_radius.dependents import UNREADABLE, fetch_json
from blast_radius.sources import pypi_release, tagged_commit
from draft import read_text_files, repository_url

DAYS = 365
MOST = 60  # lines kept for each file
LOCKS = re.compile(r"(^|/)(uv|poetry|pdm)\.lock$|(^|/)requirements[^/]*\.txt$|\.(json|ipynb|csv|svg)$")


def archive_url(name, version):
    return next(file["url"] for file in pypi_release(name, version) if file["filename"].endswith(".tar.gz"))


def collect(name, spec, package, imports):
    library, new = spec["library"]["name"], spec["library"]["new"]
    start = datetime.fromisoformat(spec["exclude_newer"])
    end = (start + timedelta(days=DAYS)).isoformat()
    later = [str(version) for version, uploaded, _ in pick.stable(package["releases"])
             if spec["exclude_newer"] < uploaded < end]
    found = {"project": name, "later_versions": len(later), "last": later[-1] if later else None, "limits": [], "changes": {}}
    if not later:
        return found
    seen = None
    for version in later:
        raw = next(text for text in package["releases"] if str(pick.Version_or_none(text)) == version)
        try:
            info = fetch_json(f"https://pypi.org/pypi/{package['name']}/{raw}/json")["info"]
        except UNREADABLE:
            continue
        limits = pick.always_needs(info["requires_dist"], library, spec["python"])
        if limits != seen:
            found["limits"].append({"version": version, "requirements": limits,
                                    "allows_new": pick.allows(limits, new) if limits else None})
            seen, links = limits, info.get("project_urls") or package["links"] or {}
    links = package["links"] or {}
    source = spec["dependent"]["source"]
    tag = next(filter(None, (tagged_commit(links, package["name"], version) for version in reversed(later[-3:]))), None)
    if "github" not in source:
        tag = None  # compare like with like
    elif not tag:
        found["problem"] = "no tag for a later version"
        return found
    try:
        before = read_text_files(repository_url((source["github"], source["commit"])) if "github" in source else
                                 archive_url(package["name"], source["version"]))
        after = read_text_files(repository_url(tag) if tag else archive_url(package["name"], raw))
    except Exception as exc:  # any archive that cannot be read is a gap in the evidence, not a reason to stop
        found["problem"] = f"source could not be read: {exc!r}"[:200]
        return found
    major = new.split(".")[0]
    names = "|".join(re.escape(n) for n in sorted({library, library.replace("-", "_"), *imports}))
    # In prose, the name alone says little: "rich" and "datasets" are also words.
    prose = re.compile(rf"(?<![\w/-])({names})(?![\w/-]).*(?<![\d.])(v?{major}(\.\d+)*(\.x)?(?![\d.])|"
                       rf"compat|support|break|broke|incompat|pin\b|upgrade|update|bump|deprecat|removed|newer|latest)", re.IGNORECASE)
    in_code = re.compile(rf"^.\s*(from|import)\s+({'|'.join(map(re.escape, imports))})\b|\b({'|'.join(map(re.escape, imports))})\.\w|__version__|version_info|except (ImportError|AttributeError|TypeError)")
    using = re.compile(rf"^\s*(from|import)\s+({'|'.join(map(re.escape, imports))})\b", re.MULTILINE)
    for path in sorted(before.keys() | after.keys()):
        old, now = before.get(path, ""), after.get(path, "")
        if old == now or LOCKS.search(path):
            continue
        # In a file that uses the library, any line may be the fix, so say how much changed.
        lines = [line for line in difflib.unified_diff(old.splitlines(), now.splitlines(), n=0, lineterm="")
                 if line[:1] in "+-" and line[:3] not in ("+++", "---")]
        uses = path.endswith(".py") and bool(using.search(old) or using.search(now))
        kept = [line[:240] for line in lines if prose.search(line) or (uses and in_code.search(line))]
        if kept:
            found["changes"][path] = {"lines": kept[:MOST], "changed_lines": len(lines), "uses_library": uses}
    return found


def main(specs, packages, out, *names):
    imports = json.loads(Path(__file__).with_name("imports.json").read_text())
    known = {}
    with open(packages) as lines:
        wanted = {name.split("/")[1] for name in names}
        for line in lines:
            package = json.loads(line)
            if package["name"] in wanted:
                known[package["name"]] = package

    def one(name):
        spec = json.loads(Path(specs, f"{name}.json").read_text())
        return collect(name, spec, known[name.split("/")[1]], imports[spec["library"]["name"]])

    with ThreadPoolExecutor(4) as threads:
        found = list(threads.map(one, names))
    Path(out).write_text(json.dumps(found, indent=1) + "\n")


if __name__ == "__main__":
    main(*sys.argv[1:])
