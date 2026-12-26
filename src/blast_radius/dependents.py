"""Find published packages that depend on a library, among the most downloaded ones on PyPI."""
import http.client
import json
import re
from concurrent.futures import ThreadPoolExecutor

from .runner import normalize
from .sources import SourceError, _open

TOP_PACKAGES = "https://hugovk.dev/top-pypi-packages/top-pypi-packages.min.json"
REQUIREMENT = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
WORKERS = 32
USUAL = 5000  # packages to look through, by downloads
ENOUGH = 20  # dependents, or else look through all of them
UNREADABLE = (SourceError, OSError, ValueError, http.client.HTTPException)


def requirements_on(library, requires_dist):
    """The entries of a package's `requires_dist` that name this library."""
    return [line for line in requires_dist or []
            if (match := REQUIREMENT.match(line)) and normalize(match[1]) == normalize(library)]


def fetch_json(url):
    for last in (False, False, True):
        try:
            with _open(url) as reply:
                return json.load(reply)
        except UNREADABLE:
            if last:
                raise


def look(library, name):
    """What the latest version of one package says about itself, and about this library."""
    release = fetch_json(f"https://pypi.org/pypi/{name}/json")
    info = release["info"]
    return {"name": name, "version": info["version"], "requirements": requirements_on(library, info["requires_dist"]),
            "links": info.get("project_urls") or {}, "extras": info.get("provides_extra") or [], "files": release["urls"]}


def find(library, top, progress=lambda message: None):
    """Return (the packages that depend on it, number that could not be read, number tried).

    With `top` None, look through more packages if few of the first ones use the library.
    """
    try:
        rows = fetch_json(TOP_PACKAGES)["rows"][:top]
    except (*UNREADABLE, KeyError) as exc:
        raise SourceError(f"could not read the list of popular packages: {exc!r}") from exc
    first = len(rows) if top else min(USUAL, len(rows))
    progress(f"reading the requirements of {first} packages")

    def read(row):
        try:
            return look(library, row["project"])
        except (*UNREADABLE, KeyError):
            return None

    found, unread = [], 0

    def go_through(start, end):
        nonlocal unread
        with ThreadPoolExecutor(WORKERS) as pool:
            for rank, answer in enumerate(pool.map(read, rows[start:end]), start + 1):
                if rank % 1000 == 0:
                    progress(f"{rank} of {end} read, {len(found)} found")
                if answer is None:
                    unread += 1
                elif answer["requirements"]:
                    found.append({"rank": rank, **answer})

    go_through(0, first)
    if first < len(rows) and len(found) < ENOUGH:
        progress(f"only {len(found)} found, so reading {len(rows) - first} more")
        go_through(first, len(rows))
        first = len(rows)
    return found, unread, first
