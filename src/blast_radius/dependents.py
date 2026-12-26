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
UNREADABLE = (SourceError, OSError, ValueError, http.client.HTTPException)


def requirements_on(library, requires_dist):
    """The entries of a package's `requires_dist` that name this library."""
    return [line for line in requires_dist or []
            if (match := REQUIREMENT.match(line)) and normalize(match[1]) == normalize(library)]


def _fetch(url):
    for last in (False, False, True):
        try:
            with _open(url) as reply:
                return json.load(reply)
        except UNREADABLE:
            if last:
                raise


def find(library, top, progress=lambda message: None):
    """Return ([(rank, name, version, requirements)], number that could not be read, number tried)."""
    try:
        rows = _fetch(TOP_PACKAGES)["rows"][:top]
    except (*UNREADABLE, KeyError) as exc:
        raise SourceError(f"could not read the list of popular packages: {exc!r}") from exc
    progress(f"reading the requirements of {len(rows)} packages")

    def look(row):
        try:
            info = _fetch(f"https://pypi.org/pypi/{row['project']}/json")["info"]
        except (*UNREADABLE, KeyError):
            return None
        return info["version"], requirements_on(library, info["requires_dist"])

    found, unread = [], 0
    with ThreadPoolExecutor(WORKERS) as pool:
        for rank, (row, answer) in enumerate(zip(rows, pool.map(look, rows)), 1):
            if rank % 1000 == 0:
                progress(f"{rank} of {len(rows)} read, {len(found)} found")
            if answer is None:
                unread += 1
            elif answer[1]:
                found.append((rank, row["project"], *answer))
    return found, unread, len(rows)
