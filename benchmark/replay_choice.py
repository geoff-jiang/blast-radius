"""Ask the rules of `choose` which projects a release would affect, with every project as it was on that day.

usage: replay_choice.py PICKED OUT [RELEASE...]

`blast-radius choose` reads today's packages, so this fetches the archives itself. How the versions are
compared, what counts as a use, the order and the 12 picks are all the code of `choose`.
"""
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from blast_radius import choose
from blast_radius.sandbox import Session, build_image
from blast_radius.sources import SourceError, pypi_release
from blast_radius.spec import Limits

COUNT = 12


def replay(release, ca_bundle):
    pool = sorted((project for project in release["projects"] if not project.get("problem")),
                  key=lambda project: project["rank"])[:choose.MOST_READ]
    with tempfile.TemporaryDirectory(prefix="blast-radius-replay-") as tmp:
        folder = Path(tmp, "input")
        folder.mkdir()
        folder.chmod(0o755)
        library = release["library"]
        old = choose.fetch(pypi_release(library, release["old"]), folder / "old")
        new = choose.fetch(pypi_release(library, release["new"]), folder / "new")
        requires = [choose.published_requirements(library, release[side]) for side in ("old", "new")]
        dropped = choose.dropped_requirements(*requires, folder)

        def get(numbered):
            number, project = numbered
            try:
                return choose.fetch(project["files"], folder / f"project-{number}")
            except SourceError:
                return None

        with ThreadPoolExecutor(8) as threads:
            archives = list(threads.map(get, enumerate(pool)))
        job = {"old": old, "new": new, "new_version": release["new"], "dropped": dropped,
               "projects": {project["name"]: {"archive": archive, "requirements": project["requirements"]}
                            for project, archive in zip(pool, archives) if archive}}
        (folder / "scan.json").write_text(json.dumps(job))
        for path in folder.iterdir():
            path.chmod(0o644)
        limits = Limits()
        with Session(build_image("3.12"), limits, folder, ca_bundle) as session:
            done = session.run("scan", ["python", "-I", "/opt/blast-radius/scan.py"],
                               seconds=limits.test_seconds, outputs=["scan.json"])
        scan = json.loads(done.files["scan.json"])
    ranked = choose.rank(pool, scan["projects"], COUNT, compiled=bool(scan["compiled"]))
    return {"release": release["id"], "changes": len(scan["changes"]), "compiled": scan["compiled"],
            "requirement_changes": choose.requirement_changes(*requires), "read": len(pool), "projects": [
                {key: project[key] for key in ("name", "version", "worst", "uses", "allows_new", "uses_library", "error", "chosen")}
                for project in ranked]}


def main(picked, out, *only):
    Path(out).mkdir(parents=True, exist_ok=True)
    for release in json.loads(Path(picked).read_text()):
        if release["id"] not in only:
            continue
        plan = replay(release, os.environ.get("BLAST_RADIUS_CA_BUNDLE"))
        Path(out, f"{release['id']}.json").write_text(json.dumps(plan, indent=1) + "\n")
        flagged = sum(bool(project["worst"]) for project in plan["projects"])
        print(f"{release['id']}: {plan['changes']} changes, {flagged} of {plan['read']} projects use one", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
