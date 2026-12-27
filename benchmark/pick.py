"""Pick the releases and the order of the projects, by the rules in RULES.md.

usage: pick.py METADATA OUT

METADATA is what fetch.py saved. No result of any test run is read here, and no
changelog either, so nothing about what broke can influence the choice.
"""
import hashlib
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

from blast_radius.dependents import UNREADABLE, fetch_json
from blast_radius.runner import normalize

FIRST, LAST = "2023-07", "2026-07"  # releases from July 2023 to June 2026
RELEASES = 24
PILOT = 3  # the next ones in the same order, for trying out the rules
MIN_DEPENDENTS = 25
MIN_POOL = 20
# Blast Radius was built or tried on these.
SEEN = {"httpx", "click", "werkzeug", "packaging", "qrcode", "docstring-parser", "pygithub", "icalendar",
        "gql", "qrbill", "croniter", "rpds-py", "pytest-asyncio", "br-toylib"}


def python_for(released_at):
    """The Python version a release is tested on."""
    return "3.11" if released_at < "2024" else "3.12"


def always_needs(requires_dist, library=None, python="3.12"):
    """The libraries that a package needs on Linux without any extra, or its requirements on one of them."""
    place = {"extra": "", "python_version": python, "python_full_version": f"{python}.0", "sys_platform": "linux",
             "platform_system": "Linux", "platform_machine": "x86_64", "os_name": "posix",
             "implementation_name": "cpython", "platform_python_implementation": "CPython"}
    found = defaultdict(list)
    for line in requires_dist or []:
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            continue
        if not requirement.marker or requirement.marker.evaluate(place):
            found[normalize(requirement.name)].append(line)
    return found[library] if library else found


def stable(releases):
    """[(version, first upload, files)] from lowest to highest, without pre-releases and withdrawn versions."""
    found = []
    for text, files in releases.items():
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        if not (version.is_prerelease or all(file["yanked"] for file in files)):
            found.append((version, min(file["uploaded"] for file in files), files))
    return sorted(found, key=lambda entry: entry[0])


def pure(files):
    wheels = [file["name"] for file in files if file["name"].endswith(".whl")]
    return bool(wheels) and all(name.endswith("-none-any.whl") for name in wheels)


def newest_major(releases):
    """The latest new major version in the window, with the version people had before it."""
    versions, best = stable(releases), None
    for version, uploaded, files in versions:
        before = [entry for entry in versions if entry[0] < version and entry[1] < uploaded]
        if not before or not FIRST <= uploaded < LAST:
            continue
        old, _, old_files = before[-1]
        by_date = version.major in (int(uploaded[:4]), int(uploaded[2:4]))
        if version.major > old.major and not by_date and pure(files) and pure(old_files):
            if best is None or uploaded > best["released_at"]:
                best = {"old": str(old), "new": str(version), "released_at": uploaded}
    return best


def allows(requirements, version):
    return all(Requirement(line).specifier.contains(version, prereleases=True) for line in requirements)


def as_it_was(package, name, library, release):
    """The project's latest stable version when the library was released, or None if it did not use it then."""
    before = [entry for entry in stable(package["releases"]) if entry[1] < release["released_at"]]
    if not before:
        return None
    version = str(before[-1][0])
    raw = next(text for text in package["releases"] if text == version or Version_or_none(text) == before[-1][0])
    try:
        info = fetch_json(f"https://pypi.org/pypi/{name}/{raw}/json")
    except UNREADABLE:
        return {"name": name, "version": raw, "problem": "could not be read"}
    requirements = always_needs(info["info"]["requires_dist"], library, python_for(release["released_at"]))
    if not requirements:
        return None
    return {"name": name, "version": raw, "rank": package["rank"], "requirements": requirements,
            "allows_old": allows(requirements, release["old"]), "allows_new": allows(requirements, release["new"]),
            "links": info["info"].get("project_urls") or package["links"] or {},
            "extras": info["info"].get("provides_extra") or [],
            "files": [{key: file[key] for key in ("url", "packagetype", "size", "digests", "filename")}
                      for file in info["urls"]]}


def Version_or_none(text):
    try:
        return Version(text)
    except InvalidVersion:
        return None


def order(release_id, name):
    """A fixed order that has nothing to do with the project itself."""
    return hashlib.sha256(f"{release_id}/{name}".encode()).hexdigest()


def main(metadata, out):
    packages, users = {}, defaultdict(set)
    with open(metadata) as lines:
        for line in lines:
            package = json.loads(line)
            packages[package["name"]] = package
            for library in always_needs(package["requires_dist"]):
                users[library].add(package["name"])
    picked = []
    for library, package in packages.items():  # by downloads
        if len(picked) == RELEASES + PILOT:
            break
        if library in SEEN or len(users[library]) < MIN_DEPENDENTS:
            continue
        release = newest_major(package["releases"])
        if not release:
            continue
        release = {"id": f"{library}-{release['new']}", "library": library, "rank": package["rank"], **release}
        with ThreadPoolExecutor(32) as threads:
            pool = [found for found in threads.map(
                lambda name: as_it_was(packages[name], name, library, release), sorted(users[library] - {library})) if found]
        usable = [project for project in pool if project.get("allows_old") and project.get("allows_new")]
        release["pool"] = {
            "use_it_now": len(users[library]), "used_it_then": len(pool), "limits_allow_both": len(usable),
            "limits_rule_out_new": sum(project.get("allows_new") is False for project in pool)}
        if len(usable) < MIN_POOL:
            print("skipped", release["id"], release["pool"], flush=True)
            continue
        release["role"] = "pilot" if len(picked) >= RELEASES else "benchmark"
        release["projects"] = sorted(pool, key=lambda project: order(release["id"], project["name"]))
        picked.append(release)
        print(release["role"], release["id"], release["old"], release["released_at"][:10], release["pool"], flush=True)
    Path(out).write_text(json.dumps(picked, indent=1) + "\n")


if __name__ == "__main__":
    main(*sys.argv[1:])
