"""Choose which projects to test, and say why.

The choice is made by rules, not by a model: what did the release change, which
popular projects use those things, and which few of them cover the most changes.
The same inputs always give the same plan.
"""
import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import dependents
from .behavior import FROM_PROJECT, printable
from .runner import normalize
from .sandbox import SandboxError, Session, build_image, require_gvisor, work_directory
from .sources import SourceError, download, pack_directory, pypi_release, tagged_commit
from .spec import NAME, VERSION, Limits, SpecError

# From worst to least, as scan.py names them.
KINDS = {
    "removed": "uses something that is gone",
    "signature": "calls something whose arguments changed",
    "default": "calls something with a new default",
    "code": "uses something whose code changed",
    "indirect": "uses something that relies on changed code",
}
MOST_READ = 300  # dependents, by downloads
MAX_ARCHIVE = 40 * 1024 * 1024
CONTROLS = 2
TEST_EXTRAS = ("test", "tests", "testing", "dev")
BLOCKED = 4  # one place in this many is for projects that do not allow the new version yet


def make_plan(library, old, new, new_version, top, extra, count, out, ca_bundle, progress):
    if not (NAME.fullmatch(library) and VERSION.fullmatch(old)):
        raise SpecError("not a valid library name and version")
    require_gvisor()
    local = Path(new).resolve() if Path(new).exists() else None
    if not local and not VERSION.fullmatch(new):
        raise SpecError(f"{new} is neither a version nor a file")
    new_version = new_version or (version_in_name(local) if local else new)
    out = Path(out)
    with work_directory() as tmp:
        folder = Path(tmp, "input")
        folder.mkdir()
        folder.chmod(0o755)
        progress("fetching both versions of the library")
        old_release = pypi_release(library, old)
        old_archive = fetch(old_release, folder / "old")
        new_release = None if local else pypi_release(library, new)
        new_archive = copy_local(local, folder / "new") if local else fetch(new_release, folder / "new")
        if not old_archive or not new_archive:
            raise SourceError(f"{library} has no archive that can be read for one of the versions")
        dropped = {} if local else dropped_requirements(library, old, new, folder)
        requirements = [] if local else requirement_changes(library, old, new)

        found, unread, total = dependents.find(library, top, progress)
        for name in extra:
            if not NAME.fullmatch(name):
                raise SpecError(f"{name} is not a valid project name")
            if normalize(name) not in {normalize(project["name"]) for project in found}:
                try:
                    found.append({"rank": None, **dependents.look(library, name)})
                except (*dependents.UNREADABLE, KeyError) as exc:
                    raise SourceError(f"could not read {name} on PyPI: {exc}") from exc
        found = [project for project in found if normalize(project["name"]) != normalize(library)]
        # Packages that were asked for by name are always read.
        read = [project for project in found if project["rank"] is None]
        read += [project for project in found if project["rank"] is not None][:MOST_READ]
        progress(f"reading the code of {len(read)} projects")

        def get(numbered):
            number, project = numbered
            try:
                return fetch(project["files"], folder / f"project-{number}")
            except SourceError:
                return None

        with ThreadPoolExecutor(8) as pool:
            archives = list(pool.map(get, enumerate(read)))
        job = {"old": old_archive, "new": new_archive, "new_version": new_version, "dropped": dropped,
               "projects": {project["name"]: {"archive": archive, "requirements": project["requirements"]}
                            for project, archive in zip(read, archives) if archive}}
        (folder / "scan.json").write_text(json.dumps(job))
        for path in folder.iterdir():
            path.chmod(0o644)
        limits = Limits()
        with Session(build_image("3.12"), limits, folder, ca_bundle) as session:
            done = session.run("scan", ["python", "-I", "/opt/blast-radius/scan.py"],
                               seconds=limits.test_seconds, outputs=["scan.json"])
        try:
            scan = json.loads(done.files["scan.json"])
        except (KeyError, ValueError):
            raise SandboxError("could not work out what changed: "
                               + printable(done.log.decode(errors="replace").strip()[-300:])) from None

    plan = {
        "library": library, "old": old, "new": str(local) if local else new, "new_version": new_version,
        "looked_through": total, "unread": unread, "depend_on_it": len(found),
        "changes": scan["changes"], "dropped_requirements": sorted(dropped), "requirement_changes": requirements,
        "projects": rank(read, scan["projects"], count),
        "not_read": [project["name"] for project in found if project not in read],
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    chosen = [project for project in plan["projects"] if project["chosen"]]
    with ThreadPoolExecutor(8) as pool:
        tagged = list(pool.map(lambda p: tagged_commit(p["links"], p["name"], p["version"]), chosen))
    for project, source in zip(chosen, tagged):
        name = normalize(project["name"])
        for path, spec in ((out / f"{name}.json", draft_spec(plan, project)),
                           (out / f"{name}-tests.json", source and draft_spec(plan, project, source))):
            path.unlink(missing_ok=True)  # from an earlier plan
            if spec:
                path.write_text(json.dumps(spec, indent=2) + "\n")
    return plan


def rank(read, scanned, count, controls=CONTROLS):
    """Order projects by the worst change they use, then by downloads, and choose the ones to test.

    First, one project for each change that anyone uses, so that twelve projects do
    not all test the same thing. Then the rest in order. A quarter of these places is
    for projects that do not allow the new version yet. The last places go to
    popular projects that use the library but nothing that changed: if those break,
    this analysis missed something.
    """
    order = list(KINDS)
    projects = []
    for place, project in enumerate(read):
        result = scanned.get(project["name"], {"error": "no archive that could be read"})
        uses = result.get("uses", [])
        worst = uses[0]["kind"] if uses else None
        projects.append({
            "name": project["name"], "version": project["version"], "rank": project["rank"],
            "requirements": project["requirements"], "links": project["links"],
            "extras": project.get("extras", []),
            "has_source": any(f["packagetype"] == "sdist" for f in project["files"]),
            "worst": worst, "uses": uses, "allows_new": result.get("allows_new"),
            "uses_library": result.get("uses_library"), "error": result.get("error"),
            "chosen": None, "same_code_as": None,
            # Projects that can upgrade come before those whose limits say no, and certain
            # uses before those matched by name only.
            "_key": (result.get("allows_new") is False, order.index(worst) if uses else len(order),
                     bool(uses and uses[0].get("by_name")), project["rank"] or 0, place),
        })
    projects.sort(key=lambda project: project["_key"])
    # Two packages can be one project under two names.
    first = {}
    for project in projects:
        if project["worst"]:
            twin = first.setdefault(json.dumps(project["uses"], sort_keys=True), project["name"])
            project["same_code_as"] = twin if twin != project["name"] else None
    affected = [project for project in projects if project["worst"] and not project["same_code_as"]]
    calm = [project for project in projects if project["uses_library"] and not project["worst"]]
    calm = calm[:min(controls, count)]
    blocked = [project for project in affected if project["allows_new"] is False]
    able = [project for project in affected if project["allows_new"] is not False]
    places = count - len(calm)
    for_blocked = max(places - len(able), min(len(blocked), places // BLOCKED))
    _cover(able, places - for_blocked, order)
    _cover(blocked, for_blocked, order)
    for project in calm:
        project["chosen"] = "control: uses nothing that changed"
    for project in projects:
        del project["_key"]
    return projects


def _cover(projects, room, order):
    """Choose up to `room` of these: one for each change in use, then the next in order."""
    users = defaultdict(list)
    for project in projects:
        for use in project["uses"]:
            users[use["what"]].append((order.index(use["kind"]), project))
    covered, chosen = set(), 0
    for _, _, what in sorted((min(kind for kind, _ in used), -len(used), what) for what, used in users.items()):
        if chosen >= room:
            break
        if what not in covered:
            project = min(users[what], key=lambda used: (used[0], used[1]["_key"]))[1]
            project["chosen"] = f"covers {what}"
            covered |= {use["what"] for use in project["uses"]}
            chosen += 1
    for project in projects:
        if chosen < room and not project["chosen"]:
            project["chosen"] = "next in order"
            chosen += 1


def draft_spec(plan, project, tagged=None):
    """A starting point. From PyPI it suits scripts. From GitHub, if `tagged`, it suits the project's tests."""
    extras = sorted({extra for line in project["requirements"] for extra in re.findall(r"extra == ['\"]([\w.-]+)['\"]", line)})
    return {
        "library": {"name": plan["library"], "old": plan["old"],
                    "new": plan["new"] if plan["new"] == plan["new_version"] else {"path": plan["new"]}},
        "dependent": {
            "name": normalize(project["name"]),
            "source": {"github": tagged[0], "commit": tagged[1]} if tagged else
                      {"pypi": project["name"], "version": project["version"]},
            "extras": extras[:1] + ([extra for extra in TEST_EXTRAS if extra in project["extras"]][:1] if tagged else []),
            "extra_requirements": ["pytest"],
            **({"ignore_limits": True} if project["allows_new"] is False else {}),
        },
    }


def explain(plan, most=25):
    changes = plan["changes"]
    lines = [f"{plan['library']} {plan['old']} to {plan['new_version'] or plan['new']}: {len(changes)} things changed"]
    used = {use["what"] for project in plan["projects"] for use in project["uses"]}
    lines.append(f"{plan['depend_on_it']} of the {plan['looked_through']} most downloaded packages depend on it"
                 + (f" ({plan['unread']} could not be read)" if plan["unread"] else "")
                 + f". {sum(bool(p['worst']) for p in plan['projects'])} use something that changed.")
    if plan["dropped_requirements"]:
        lines.append(f"No longer required: {', '.join(plan['dropped_requirements'])}")
    if plan["requirement_changes"]:
        lines.append(f"Requirements that changed: {printable('; '.join(plan['requirement_changes']), 1000)}")
    gone = [change["what"] for change in changes if change["kind"] == "removed" and not
            any(part.startswith("_") for part in change["what"].split("."))]
    if gone:
        lines.append(f"Removed: {printable(', '.join(gone[:most]), 1500)}"
                     + (f", and {len(gone) - most} more in plan.json" if len(gone) > most else ""))
    chosen = [project for project in plan["projects"] if project["chosen"]]
    lines += ["", f"Test these {len(chosen)} {FROM_PROJECT}:"]
    for number, project in enumerate(chosen, 1):
        place = f"number {project['rank']} by downloads" if project["rank"] else "asked for"
        limits = ", but its limits rule out the new version" if project["allows_new"] is False else ""
        lines.append(printable(f"{number:3}. {project['name']} {project['version']} ({place}{limits}): {project['chosen']}"))
        for use in project["uses"][:3]:
            guess = ", matched by name only" if use.get("by_name") else ""
            lines.append(printable(f"       {KINDS[use['kind']]}: {use['what']} at {use['where']}{guess}"))
    rest = [project for project in plan["projects"]
            if project["worst"] and not project["chosen"] and not project["same_code_as"]]
    if rest:
        lines += ["", f"Also use something that changed, but were not chosen: {printable(', '.join(p['name'] for p in rest), 1500)}"]
    unknown = [project for project in plan["projects"] if project["error"]]
    if unknown:
        lines.append(f"Could not be read: {printable(', '.join(p['name'] for p in unknown), 600)}")
    lines.append(f"The {len(used)} changes in use, and every project's evidence, are in plan.json.")
    return "\n".join(lines)


def fetch(files, stem):
    """Download the archive that shows best what users get. Returns its file name, or None."""
    wheels = sorted((f for f in files if f["packagetype"] == "bdist_wheel"),
                    key=lambda f: ("none-any" not in f["filename"], "x86_64" not in f["filename"], f["filename"]))
    archives = [f for f in files if f["packagetype"] == "sdist" and f["filename"].endswith((".tar.gz", ".zip"))]
    for f in [*wheels[:1], *archives]:
        if f["size"] <= MAX_ARCHIVE:
            suffix = next(s for s in (".whl", ".zip", ".tar.gz") if f["filename"].endswith(s))
            path = stem.with_name(stem.name + suffix)
            download(f["url"], path, f["digests"]["sha256"])
            return path.name
    return None


def copy_local(path, stem):
    if path.is_dir():
        pack_directory(path, stem.with_name("new.tar.gz"), "library")
        return "new.tar.gz"
    for suffix in (".whl", ".zip", ".tar.gz"):
        if path.name.endswith(suffix):
            stem.with_name("new" + suffix).write_bytes(path.read_bytes())
            return "new" + suffix
    raise SpecError(f"{path.name} is not a wheel, a source archive or a folder")


def version_in_name(path):
    """The version in the name of a wheel or source archive, or None for a folder."""
    if path.is_dir():
        return None
    parts = re.sub(r"\.(whl|zip|tar\.gz)$", "", path.name).split("-")
    return parts[1] if len(parts) > 1 and VERSION.fullmatch(parts[1]) else None


def requirement_changes(library, old, new):
    """What each version asks for that the other does not, extras included."""
    before, after = (set(dependents.fetch_json(f"https://pypi.org/pypi/{library}/{version}/json")["info"]["requires_dist"] or [])
                     for version in (old, new))
    return [f"was {line}" for line in sorted(before - after)] + [f"now {line}" for line in sorted(after - before)]


def dropped_requirements(library, old, new, folder):
    """Download what the old version always required and the new one does not mention as required."""
    def required(version):
        info = dependents.fetch_json(f"https://pypi.org/pypi/{library}/{version}/json")["info"]
        return {normalize(match[1]) for line in info["requires_dist"] or []
                if "extra ==" not in line and (match := dependents.REQUIREMENT.match(line))}

    try:
        gone = sorted(required(old) - required(new))
        archives = {}
        for number, name in enumerate(gone):
            files = dependents.fetch_json(f"https://pypi.org/pypi/{name}/json")["urls"]
            archives[name] = fetch(files, folder / f"dropped-{number}")
    except (*dependents.UNREADABLE, KeyError) as exc:
        raise SourceError(f"could not compare the requirements of {library}: {exc}") from exc
    return {name: archive for name, archive in archives.items() if archive}
