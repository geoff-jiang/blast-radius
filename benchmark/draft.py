"""Draft a test setup for the first projects of each release, by the rules in RULES.md.

usage: draft.py PICKED ROLE FIRST LAST OUT

Every project gets the same rules and no setup is edited by hand, so nobody can
nurse the interesting ones. For each candidate from place FIRST up to LAST, OUT gets
RELEASE/NAME.json (old against new) and RELEASE/NAME.same.json (old against old).
drafts.json says what became of each candidate.
"""
import configparser
import io
import json
import re
import sys
import tarfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

from blast_radius.runner import normalize
from blast_radius.sources import SourceError, _open, tagged_commit
from pick import python_for

MAX_ARCHIVE = 200 * 1024 * 1024
MAX_FILE = 1024 * 1024
TEXT = {".py", ".md", ".rst", ".txt", ".toml", ".cfg", ".ini", ".in", ".yml", ".yaml", ""}
MAX_UNPACKED = 1500 * 1024 * 1024
# Test names are used if there are any, and otherwise development names.
TEST_NAMES = ("test", "tests", "testing", "unittest", "unit-test", "test-dependencies")
DEV_NAMES = ("dev", "develop", "development", "dev-dependencies")
TEST_FILE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
LIMITS = {"prepare_seconds": 900, "test_seconds": 900}
# pytest plugins that a test suite cannot run without, by what gives their use away.
PLUGINS = {
    "pytest-asyncio": r"asyncio_mode|mark\.asyncio|pytest_asyncio",
    "anyio": r"mark\.anyio",
    "pytest-mock": r"\bmocker\b",
    "pytest-httpx": r"\bhttpx_mock\b|pytest_httpx",
    "pytest-cov": r"--cov\b|--no-cov\b",
    "pytest-xdist": r"(?<!\w)-n[ =]?(auto|\d)|xdist",
    "pytest-timeout": r"mark\.timeout|--timeout",
    "pytest-benchmark": r"--benchmark|\bbenchmark\(",
    "pytest-subtests": r"\bsubtests\b",
    "pytest-regressions": r"\b(data|file|num)_regression\b",
    "pytest-django": r"DJANGO_SETTINGS_MODULE|mark\.django_db",
    "pytest-randomly": r"randomly_seed",
    "syrupy": r"syrupy|\bsnapshot\b",
    "freezegun": r"\bfreezegun\b",
    "responses": r"^\s*import responses|^\s*from responses",
    "requests-mock": r"\brequests_mock\b",
    "respx": r"\brespx\b",
    "hypothesis": r"\bhypothesis\b",
    "parameterized": r"^\s*from parameterized",
    "time-machine": r"\btime_machine\b",
    "mock": r"^\s*import mock\b|^\s*from mock import",
}


def repository_url(source):
    return f"https://codeload.github.com/{source[0]}/tar.gz/{source[1]}"


def read_text_files(url, wanted=lambda path: path.suffix in TEXT):
    """The text files of a .tar.gz of source code, by path. Nothing is written to disk."""
    with _open(url) as reply:
        packed = reply.read(MAX_ARCHIVE + 1)
    if len(packed) > MAX_ARCHIVE:
        raise SourceError("its repository is too large")
    files, total = {}, 0
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        for info in archive:
            total += info.size
            if total > MAX_UNPACKED:
                raise SourceError("its repository is too large")
            path = PurePosixPath(*PurePosixPath(info.name).parts[1:])
            if info.isreg() and info.size <= MAX_FILE and wanted(path):
                files[str(path)] = archive.extractfile(info).read().decode(errors="replace")
    return files


def about_tests(path):
    """Whether a file can say how a project is tested."""
    return path.suffix in (".toml", ".cfg", ".ini", ".txt", ".in") or path.name in ("setup.py", "conftest.py") \
        or (path.suffix == ".py" and re.search(r"(^|/)tests?(/|_)|_test\.py$", str(path)))


def toml(text):
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def ini(text):
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        pass
    return parser


def find_folder(files, name):
    """The folder in the repository that holds this package, or None for the top."""
    named = []
    for path, text in files.items():
        folder = str(PurePosixPath(path).parent)
        found = None
        if path.endswith("pyproject.toml"):
            data = toml(text)
            found = data.get("project", {}).get("name") or data.get("tool", {}).get("poetry", {}).get("name")
        elif path.endswith("setup.cfg"):
            found = ini(text).get("metadata", "name", fallback=None)
        elif path.endswith("setup.py"):
            match = re.search(r"\bname\s*=\s*['\"]([\w.-]+)['\"]", text)
            found = match and match[1]
        if found and normalize(str(found)) == name:
            named.append(folder)
    if not named or "." in named:
        return None
    return min(named, key=lambda folder: (folder.count("/"), folder))


def prefer(names):
    """Which of these named lists to use: those for tests, or else those for development."""
    names = sorted(names)
    return [n for n in names if normalize(n) in TEST_NAMES] or [n for n in names if normalize(n) in DEV_NAMES]


def poetry_lines(table):
    """Poetry's own way to write requirements, as names with the lowest version that it asks for."""
    lines = []
    for name, wanted in table.items():
        optional = isinstance(wanted, dict) and (wanted.get("git") or wanted.get("path") or wanted.get("url"))
        if name == "python" or optional:
            continue
        if isinstance(wanted, list):
            wanted = wanted[0] if wanted else "*"
        extras = "[" + ",".join(wanted.get("extras", [])) + "]" if isinstance(wanted, dict) and wanted.get("extras") else ""
        version = wanted.get("version", "*") if isinstance(wanted, dict) else str(wanted)
        low = re.fullmatch(r"[\^~]\s*(\d[\w.]*)", version)
        limit = f">={low[1]}" if low else version if re.fullmatch(r"([<>=!~]=?\s*[\w.*]+\s*,?\s*)+", version) else ""
        lines.append(f"{name}{extras}{limit}")
    return lines


def setup(files, folder, extras):
    """Where the project's test requirements are, as fields of a spec."""
    prefix = f"{folder}/" if folder else ""
    config = toml(files.get(prefix + "pyproject.toml", ""))
    tool = config.get("tool", {})
    extra, wanted = prefer(extras), []
    groups = config.get("dependency-groups", {})
    group = prefer(groups)
    poetry = tool.get("poetry", {})
    poetry_groups = {name: body.get("dependencies", {}) for name, body in poetry.get("group", {}).items()}
    if poetry.get("dev-dependencies"):
        poetry_groups["dev"] = {**poetry_groups.get("dev", {}), **poetry["dev-dependencies"]}
    for name in prefer(poetry_groups):
        wanted += poetry_lines(poetry_groups[name])
    pdm = tool.get("pdm", {}).get("dev-dependencies", {})
    for name in prefer(pdm):
        wanted += pdm[name]
    wanted += tool.get("uv", {}).get("dev-dependencies", [])
    for name, body in tool.get("hatch", {}).get("envs", {}).items():
        if name in ("default", "test", "tests", "hatch-test"):
            wanted += body.get("dependencies", []) + body.get("extra-dependencies", [])
    listed = [path[len(prefix):] for path in files if path.startswith(prefix)
              and re.fullmatch(r"(requirements/)?[\w.-]*\.(txt|in)", path[len(prefix):])
              and ("requirements" in path[len(prefix):])]
    stem = lambda path: re.sub(r"requirements|\.(txt|in)$|[/_.]", "-", path).strip("-")
    requirements = [path for path in listed if re.search(r"\btests?(ing)?\b", stem(path))] \
        or [path for path in listed if re.search(r"\bdev(el|elop|elopment)?\b", stem(path))]
    # The .in file and the .txt made from it say the same.
    requirements = sorted(path for path in requirements if not (path.endswith(".txt") and path[:-4] + ".in" in requirements))
    if not (extra or group or wanted or requirements):
        tox = ini(files.get(prefix + "tox.ini", "")).get("testenv", "deps", fallback="")
        for line in map(str.strip, tox.splitlines()):
            if line.startswith("-r"):
                requirements.append(line[2:].strip().replace("{toxinidir}/", ""))
            elif re.fullmatch(r"[A-Za-z0-9][\w.\-\[\]]*\s*([<>=!~]=?\s*[\w.*]+\s*,?\s*)*", line):
                wanted.append(line)
        requirements = [path for path in requirements if prefix + path in files]
    text = "\n".join(body for path, body in files.items() if path.startswith(prefix)
                     and (path.endswith(".py") or path[len(prefix):] in ("pyproject.toml", "setup.cfg", "tox.ini", "pytest.ini")))
    plugins = [name for name, sign in PLUGINS.items() if re.search(sign, text, re.MULTILINE)]
    wanted = [line for line in wanted if isinstance(line, str)]
    named = {normalize(re.match(r"[\w.-]*", line)[0]) for line in wanted}
    wanted += [name for name in ["pytest", *plugins] if name not in named]
    fields = {"extras": extra, "groups": group, "requirements_files": requirements, "extra_requirements": wanted}
    return {key: value for key, value in fields.items() if value}


def pretend_version(files, folder, name, version):
    """GitHub archives have no git history, so tell the build tools that read the version from it."""
    prefix = f"{folder}/" if folder else ""
    text = "\n".join(files.get(prefix + path, "") for path in ("pyproject.toml", "setup.py", "setup.cfg"))
    env = {}
    if re.search(r"hatch[-_]vcs", text):
        # It does not say whose version it asks for, so only the general name works. That cannot
        # change the library's version, because pick.py takes only libraries with wheels.
        env["SETUPTOOLS_SCM_PRETEND_VERSION"] = version
    elif re.search(r"setuptools[-_]scm", text):
        env["SETUPTOOLS_SCM_PRETEND_VERSION_FOR_" + re.sub(r"[-.]", "_", name).upper()] = version
    if re.search(r"\bpbr\b", text):
        env["PBR_VERSION"] = version
    if "poetry-dynamic-versioning" in text:
        env["POETRY_DYNAMIC_VERSIONING_BYPASS"] = version
    if re.search(r"tool\.pdm\.version\]\s*\n\s*source\s*=\s*\"scm\"", text):
        env["PDM_BUILD_SCM_VERSION"] = version
    return env


def draft(release, project):
    """Returns (spec, None) or (None, why there is none)."""
    tagged = tagged_commit(project["links"], project["name"], project["version"])
    archive = next((file["url"] for file in project["files"]
                    if file["packagetype"] == "sdist" and file["filename"].endswith(".tar.gz")), None)
    # Archives on PyPI often leave the tests out, so they come second.
    problem = "no GitHub tag for its version, and no source archive"
    for source, url in ((tagged and {"github": tagged[0], "commit": tagged[1]}, tagged and repository_url(tagged)),
                        ({"pypi": project["name"], "version": project["version"]}, archive)):
        if not url:
            continue
        try:
            files = read_text_files(url, about_tests)
        except (SourceError, OSError, EOFError, tarfile.TarError) as exc:
            problem = str(exc) if "too large" in str(exc) else "its source could not be read"
            continue
        folder = find_folder(files, project["name"])
        if any(TEST_FILE.search(path) for path in files if path.startswith(folder or "")):
            break
        problem = "no pytest files in its source"
    else:
        return None, problem
    env = pretend_version(files, folder, project["name"], project["version"])
    cutoff = datetime.fromisoformat(release["released_at"]) + timedelta(seconds=1)
    return {
        "library": {"name": release["library"], "old": release["old"], "new": release["new"]},
        "python": python_for(release["released_at"]),
        "exclude_newer": cutoff.isoformat(),
        "dependent": {
            "name": project["name"], "source": source,
            **({"folder": folder} if folder else {}), **setup(files, folder, project["extras"]),
            **({"env": env} if env else {})},
        "limits": LIMITS,
    }, None


def allowed(release):
    """The projects of a release that allow both versions, in the order to try them."""
    return [project for project in release["projects"] if project.get("allows_old") and project.get("allows_new")]


def main(picked, role, first, last, out):
    releases = [release for release in json.loads(Path(picked).read_text()) if release["role"] == role]
    jobs = [(release, place, project) for release in releases
            for place, project in list(enumerate(allowed(release)))[int(first):int(last)]]
    with ThreadPoolExecutor(8) as threads:
        answers = list(threads.map(lambda job: draft(job[0], job[2]), jobs))
    drafts = Path(out, "drafts.json")
    known = json.loads(drafts.read_text()) if drafts.exists() else {}
    for (release, place, project), (spec, problem) in zip(jobs, answers):
        known[f"{release['id']}/{project['name']}"] = {
            "place": place, "version": project["version"], "problem": problem}
        if spec:
            folder = Path(out, release["id"])
            folder.mkdir(parents=True, exist_ok=True)
            same = {**spec, "library": {**spec["library"], "new": spec["library"]["old"]}}
            (folder / f"{project['name']}.json").write_text(json.dumps(spec, indent=2) + "\n")
            (folder / f"{project['name']}.same.json").write_text(json.dumps(same, indent=2) + "\n")
    drafts.parent.mkdir(parents=True, exist_ok=True)
    drafts.write_text(json.dumps(known, indent=1, sort_keys=True) + "\n")
    print(f"{sum(problem is None for _, problem in answers)} of {len(jobs)} have a setup")


if __name__ == "__main__":
    main(*sys.argv[1:])
