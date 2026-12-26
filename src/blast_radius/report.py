"""Turn the saved results for one release into a report its maintainer can act on.

`build` collects the facts into plain data and `render` writes them as Markdown.
No model is involved. Explanations can be written separately and passed in, and
are shown apart from what was measured.
"""
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import quote

from . import labels
from .failures import PACKAGE, PROJECT, TESTS, UNCLEAR, analyse, clean, normalize, title
from .labels import ADDRESS
from .results import parse_tracebacks

REPORT_VERSION = 1
MAX_REPORT = 64 * 1024 * 1024


class ReportError(Exception):
    pass


# Reading the results

def find_results(paths):
    """Find finished runs at or below each path. The latest run of each dependent wins."""
    latest = {}
    for path in map(Path, paths):
        for file in [path / "result.json"] if (path / "result.json").is_file() else sorted(path.rglob("result.json")):
            directory = file.parent
            result = json.loads(file.read_text())
            if not (directory / "verdict.json").is_file():
                raise ReportError(f"{directory} has no verdict yet: run `blast-radius label {directory}` first")
            verdict = json.loads((directory / "verdict.json").read_text())
            name = normalize(result["spec"]["dependent"])
            if name not in latest or result["started"] > latest[name][1]["started"]:
                latest[name] = directory, result, verdict
    if not latest:
        raise ReportError("no finished runs found")
    releases = {(normalize(r["spec"]["library"]), _version(r, "old"), _version(r, "new"))
                for _, r, _ in latest.values()}
    if len(releases) > 1:
        found = "; ".join(f"{name} {old} to {new}" for name, old, new in sorted(releases))
        raise ReportError(f"a report covers one release, but these results cover several: {found}")
    return [latest[name] for name in sorted(latest)]


def _version(result, side):
    given = result["spec"][side]
    if isinstance(given, str):
        return given
    built = result["sides"][side]["prepare"].get("library_version") or ""
    return built if re.fullmatch(r"[\w.!+]+", built) else "local build"


def _tracebacks(directory, wanted):
    """Find a traceback for each wanted test, from the first new-side run that has one."""
    found = {}
    runs = directory / "new" / "runs"
    numbers = sorted((p for p in runs.glob("*") if p.name.isdigit()), key=lambda p: int(p.name))
    for run in numbers:
        file = run / "junit.xml"
        if wanted <= found.keys():
            break
        if file.is_file() and file.stat().st_size <= MAX_REPORT:
            for test, text in parse_tracebacks(file.read_bytes()).items():
                found.setdefault(ADDRESS.sub("0x", test), text)
    return found


# Collecting the facts

def build(runs, module=None):
    """Collect everything the report says. `module` is the library's import name, if it differs."""
    first = runs[0][1]
    library = first["spec"]["library"]
    projects, causes = [], {}
    for directory, result, verdict in runs:
        project = _project(result, verdict)
        projects.append(project)
        if verdict["label"] == labels.BROKE:
            _add_failures(project, causes, directory, result, verdict, module)
    ordered = sorted(causes.values(), key=lambda c: (
        not c["recognized"], -len(c["projects"]),
        not any(p["where"].get(PROJECT) for p in c["projects"]),
        -sum(p["failures"] for p in c["projects"]), c["id"]))
    return {
        "report_version": REPORT_VERSION,
        "library": library, "old": _version(first, "old"), "new": _version(first, "new"),
        "projects": projects, "causes": ordered,
    }


def _project(result, verdict):
    spec = result["spec"]
    counts = verdict["counts"]
    return {
        "name": spec["dependent"], "source": spec["source"], "python": spec["python"],
        "label": verdict["label"], "reason": verdict["reason"], "summary": verdict["summary"],
        "limits": _limits(verdict.get("detail"), spec["library"]), "detail": verdict.get("detail"),
        "runs": verdict["runs"], "confirmed": verdict["confirmed"],
        "other_packages_changed": verdict["other_packages_changed"],
        "exclude_newer": result.get("inputs", {}).get("exclude_newer"),
        "counts": counts,
        "times_seen": _times_seen(verdict) if verdict["label"] == labels.BROKE else None,
        "only_in_full_suite": sum(t.get("only_in_full_suite", False) for t in verdict["tests"].get("broke", [])),
    }


def _times_seen(verdict):
    """How often the least repeated failure was seen. Tests can be repeated without the whole suite."""
    return min((sum(test["new"].values()) for test in verdict["tests"].get("broke", [])),
               default=verdict["runs"]["new"])


def _limits(detail, library):
    """Pull "X depends on library<3" out of the resolver's account."""
    name = r"[\w.\-]+(?:\[[\w.\-,]+\])?(?:==[\w.!+]+)?"
    found = re.findall(rf"\b({name}) depends? on ({re.escape(library)}[<>=!~][\w.,<>=!~*+]*)", detail or "", re.I)
    limits = {}
    for who, limit in found:
        limits.setdefault((re.split(r"[\[=]", who)[0], limit.rstrip(".,")), None)
    return [f"{who} requires {limit}" for who, limit in limits]


def _add_failures(project, causes, directory, result, verdict, module):
    """Group a broken project's failures by cause and say where they happened."""
    spec = result["spec"]
    # Packages named for the tests alone. The spec does not say what extras or groups are for.
    for_tests = {normalize(re.split(r"[^\w.\-]", r.strip(), maxsplit=1)[0]) for r in spec["extra_requirements"]}
    broken = verdict["tests"].get("broke", [])
    tracebacks = _tracebacks(directory, {test["id"] for test in broken})
    where, packages, unclear = Counter(), Counter(), Counter()
    for test in broken:
        cause, location = analyse(test["message"], tracebacks.get(test["id"]),
                                  spec["library"], spec["dependent"], module)
        where[location.where] += 1
        if location.package:
            packages[location.package] += 1
        if location.why:
            unclear[location.why] += 1
        key = cause.key if cause else ("unrecognized", normalize(spec["dependent"]))
        group = causes.setdefault(key, {"id": _slug(key), "recognized": bool(cause), "names": set(), "projects": []})
        group["names"] |= cause.names if cause else set()
        group["title"] = title(key, group["names"]) if cause else None
        if not group["projects"] or group["projects"][-1]["name"] != project["name"]:
            group["projects"].append({"name": project["name"], "failures": 0, "files": 0, "where": {},
                                      "packages": [], "example": None})
        entry = group["projects"][-1]
        entry["failures"] += 1
        entry["files"] += _is_file(test["id"])
        entry["where"][location.where] = entry["where"].get(location.where, 0) + 1
        if location.package and location.package not in entry["packages"]:
            entry["packages"].append(location.package)
        # Prefer an example that shows the project's own code.
        if not entry["example"] or (location.where == PROJECT and entry["example"]["where"] != PROJECT):
            entry["example"] = {"test": test["id"].removeprefix("::"), "message": clean(test["message"])[:2000],
                                "where": location.where, **_line(location.frame, spec["source"])}
    if not broken:      # the whole suite stopped working, so there are no tests to look at
        where[UNCLEAR] = 1
        unclear["the test suite stopped without reporting on any test"] = 1
        key = ("unrecognized", normalize(spec["dependent"]))
        causes[key] = {"id": _slug(key), "recognized": False, "names": set(), "title": None, "projects": [{
            "name": project["name"], "failures": 0, "files": 0, "where": {UNCLEAR: 1}, "packages": [],
            "example": {"test": None, "message": _last_words(directory), "where": UNCLEAR,
                        "path": None, "line": None, "url": None}}]}
    verdict_where = _overall(where)
    if verdict_where == TESTS and not verdict["counts"].get("passing"):
        # A test file that fails on its own imports hides whether the project works.
        verdict_where = UNCLEAR
        where = Counter({UNCLEAR: len(broken)})
        unclear = {"the tests stopped before any of them could try the project's own code": 1}
    project.update(
        broke_in=verdict_where, where=dict(where),
        packages=[{"name": name, "failures": count, "for_tests": name in for_tests}
                  for name, count in packages.most_common()],
        unclear_because=max(unclear, key=unclear.get) if verdict_where == UNCLEAR else None)


def _overall(where):
    """One answer for a project. A failure in its own code settles it, and doubt beats the rest."""
    return next(kind for kind in (PROJECT, UNCLEAR, PACKAGE, TESTS) if where[kind])


def _is_file(test):
    return test.startswith("::")


def _slug(key):
    return re.sub(r"[^a-z0-9]+", "-", "-".join(key).lower()).strip("-")


def _line(frame, source):
    if not frame:
        return {"path": None, "line": None, "url": None}
    url = None
    if isinstance(source, dict) and source.get("github") and source.get("commit"):
        url = f"https://github.com/{source['github']}/blob/{source['commit']}/{quote(frame.path)}#L{frame.line}"
    return {"path": frame.path, "line": frame.line, "url": url}


def _last_words(directory):
    logs = sorted((directory / "new" / "runs").glob("*/output.log"))
    if not logs:
        return ""
    with logs[0].open("rb") as log:
        log.seek(max(0, logs[0].stat().st_size - 20_000))
        lines = log.read().decode(errors="replace").splitlines()
    return next((line.strip() for line in reversed(lines) if re.match(r"\s*(?:E\s+)?[\w.]*(?:Error|Exception)\b", line)),
                next((line.strip() for line in reversed(lines) if line.strip()), ""))[:2000]


# Explanations written by someone else

def add_explanations(report, data):
    """Attach explanations to causes. They must name this release and causes that exist."""
    if not isinstance(data, dict) or not isinstance(data.get("explanations"), dict):
        raise ReportError('explanations must look like {"release", "written_by", "ai", "explanations": {id: text}}')
    release = f"{report['library']} {report['new']}"
    if data.get("release") != release:
        raise ReportError(f"these explanations are for {data.get('release')}, not {release}")
    if not data.get("written_by") or not isinstance(data.get("ai"), bool):
        raise ReportError('explanations must say who wrote them in "written_by", and whether that is an AI in "ai"')
    causes = {cause["id"]: cause for cause in report["causes"]}
    unknown = sorted(data["explanations"].keys() - causes.keys())
    if unknown:
        raise ReportError(f"no such cause: {', '.join(unknown)}. This report has: {', '.join(causes) or 'none'}")
    for name, text in data["explanations"].items():
        causes[name]["explanation"] = {"text": text, "written_by": data["written_by"], "ai": data["ai"]}


# Writing it down

def code(text, limit=200):
    """Show a stranger's text as Markdown code, where it cannot add links, mentions or markup."""
    text = " ".join((text or "").split())
    text = "".join(c if c.isprintable() else "?" for c in text)
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if longest else ""
    return f"{fence}{pad}{text}{pad}{fence}" if text else "(no message)"


def cell(markdown):
    return markdown.replace("|", "\\|")


def plural(number, noun):
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def listing(items):
    items = list(items)
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _amount(entry):
    if not entry["failures"]:
        return "whole suite"
    tests = entry["failures"] - entry["files"]
    parts = [plural(tests, "test")] if tests else []
    if entry["files"]:
        parts.append(plural(entry["files"], "test file"))
    return ", ".join(parts)


def _where(where, packages):
    names = {PROJECT: "its own code", TESTS: "its tests", UNCLEAR: "can't tell",
             PACKAGE: f"through {listing(packages)}" if packages else ""}
    kinds = [kind for kind in (PROJECT, PACKAGE, TESTS, UNCLEAR) if where.get(kind)]
    text = "; ".join(names[kind] + (f" ({where[kind]:,})" if len(kinds) > 1 else "") for kind in kinds)
    return text[0].upper() + text[1:]


def _place(example):
    if not example["path"]:
        return ""
    place = code(f"{example['path']}:{example['line']}")
    return f"[{place}]({example['url']})" if example["url"] else place


def render(report):
    projects = report["projects"]
    by_label = {label: [p for p in projects if p["label"] == label] for label in labels.LABELS}
    broke = by_label[labels.BROKE]
    recognized = [c for c in report["causes"] if c["recognized"]]
    others = [c for c in report["causes"] if not c["recognized"]]
    lines = [f"# {report['library']} {report['new']}: effect on {plural(len(projects), 'project')}", ""]
    lines += _summary(report, by_label, recognized)
    if broke:
        lines += ["", "## Projects that broke", "", *_broken_table(broke, report["causes"])]
    if recognized:
        lines += ["", "## What broke them", "",
                  "Failures are grouped by what the error message says. The most widespread come first."]
        for number, cause in enumerate(recognized, 1):
            lines += ["", f"### {number}. {cause['title']}", "", *_cause(cause)]
    if others:
        lines += ["", "## Other failures", "",
                  "These also began with the new version, but the messages do not name a cause."]
        for cause in others:
            lines += ["", f"### {cause['projects'][0]['name']}", "", *_cause(cause)]
    if by_label[labels.COULD_NOT_TEST]:
        lines += ["", "## Couldn't test", ""]
        lines += [f"- **{p['name']}**: {_untested(p)}" for p in by_label[labels.COULD_NOT_TEST]]
    quiet = [p for label in (labels.UNAFFECTED, labels.ALREADY_FAILING, labels.FLAKY) for p in by_label[label]]
    if quiet:
        lines += ["", "## No break found", ""]
        lines += [f"- **{p['name']}**: {p['summary']}" for p in quiet]
    lines += ["", "## How to read this", "", *_method(report, broke)]
    return "\n".join(lines) + "\n"


def _summary(report, by_label, causes):
    broke = by_label[labels.BROKE]
    total = len(report["projects"])
    change = f"from {report['old']} to {report['new']}"
    if not broke:
        lines = [f"**No project broke** moving {change}."]
    else:
        lines = [f"**{len(broke)} of {plural(total, 'project')} broke** moving {change}."]
        shared = [c for c in causes if len(c["projects"]) > 1]
        if shared:
            lines[0] += (f" The most widespread cause affects {len(shared[0]['projects'])} of them: "
                         f"{shared[0]['title'][0].lower() + shared[0]['title'][1:]}.")
    lines.append("")
    kinds = [(PROJECT, "fail in their own code", "fails in its own code"),
             (PACKAGE, "fail through another package they use", "fails through another package it uses"),
             (TESTS, "fail only in their tests", "fails only in its tests"),
             (UNCLEAR, "fail where the results can't tell the project from its tests",
              "fails where the results can't tell the project from its tests")]
    for kind, many, one in kinds:
        found = [p["name"] for p in broke if p["broke_in"] == kind]
        if found:
            lines.append(f"- **{len(found)}** {one if len(found) == 1 else many}: {listing(found)}")
    for label, text in ((labels.UNAFFECTED, "kept passing"),
                        (labels.ALREADY_FAILING, "had no new failures, only ones the old version has too"),
                        (labels.FLAKY, "gave unreliable results, with no clear break"),
                        (labels.COULD_NOT_TEST, "couldn't be tested")):
        if by_label[label]:
            lines.append(f"- **{len(by_label[label])}** {text}: {listing(p['name'] for p in by_label[label])}")
    return lines


def _broken_table(broke, causes):
    numbers = {c["id"]: n for n, c in enumerate((c for c in causes if c["recognized"]), 1)}
    order = (PROJECT, PACKAGE, UNCLEAR, TESTS)
    lines = ["| Project | Where it fails | New failures | Still passing | Cause |", "|---|---|---|---|---|"]
    for p in sorted(broke, key=lambda p: (order.index(p["broke_in"]), p["name"])):
        entries = [(c, e) for c in causes for e in c["projects"] if e["name"] == p["name"]]
        amount = _amount({"failures": sum(e["failures"] for _, e in entries), "files": sum(e["files"] for _, e in entries)})
        if p["counts"].get("not_compared"):
            amount += f"; {plural(p['counts']['not_compared'], 'more test')} did not run"
        named = [str(numbers[c["id"]]) if c["recognized"] else "other" for c, _ in entries]
        lines.append(f"| {p['name']} | {cell(_where(p['where'], [x['name'] for x in p['packages']]))} "
                     f"| {amount} | {p['counts'].get('passing', 0):,} | {', '.join(named)} |")
    notes = []
    also_broke = {normalize(p["name"]): p["name"] for p in broke}
    for p in broke:
        for package in p["packages"]:
            note = f"- **{p['name']}** fails through {package['name']}"
            if package["name"] in also_broke:
                note += ", which broke too"
                if package["failures"] == sum(p["where"].values()):
                    note += ", so fixing that may be enough"
            if package["for_tests"]:
                note += f". It lists {package['name']} as a test requirement, so its users may not be affected"
            notes.append(note + ".")
    reasons = {}
    for p in broke:
        if p["broke_in"] == UNCLEAR:
            reasons.setdefault(p["unclear_because"], []).append(p["name"])
    notes += [f"- **{listing(names)}**: can't tell because {why}." for why, names in reasons.items()]
    for p in broke:
        if not p["confirmed"]:
            notes.append(f"- **{p['name']}** was tested only once, so this could be a random failure.")
        if p["only_in_full_suite"]:
            notes.append(f"- **{p['name']}**: {plural(p['only_in_full_suite'], 'test')} failed only as part of the whole "
                         "suite, not when repeated without it.")
        if p["other_packages_changed"]:
            notes.append(f"- **{p['name']}**: other packages changed version too, so {code(', '.join(p['other_packages_changed']))} "
                         "could be the cause instead.")
    return lines + ([""] + notes if notes else [])


def _cause(cause):
    lines = []
    if cause.get("explanation"):
        told = cause["explanation"]
        by = f"Written by {told['written_by']}{', an AI' if told['ai'] else ''}, not by the test run"
        text = str(told["text"]).strip().splitlines()
        lines += [f"> **Explanation.** {text[0] if text else ''}", *(f"> {line}".rstrip() for line in text[1:]),
                  ">", f"> _{by}._", ""]
    # The projects whose own code failed are the ones to look at first.
    for entry in sorted(cause["projects"], key=lambda e: not e["where"].get(PROJECT)):
        example = entry["example"]
        place = _place(example)
        name = f"**{entry['name']}**: " if cause["recognized"] else ""     # otherwise it is the heading
        amount = _amount(entry)
        lines.append(f"- {name}{amount if name else amount[0].upper() + amount[1:]}. {_where(entry['where'], entry['packages'])}"
                     + (f", for example at {place}." if place else "."))
        lines.append(f"  {code(example['message'], 300)}")
    return lines


def _untested(project):
    text = project["summary"]
    if project["limits"]:
        text += f" {listing(code(limit) for limit in project['limits'])}."
    elif project["detail"]:
        text += f" The installer said: {code(project['detail'], 400)}"
    return text


def _method(report, broke):
    pythons = sorted({p["python"] for p in report["projects"]})
    cutoffs = {p["exclude_newer"] for p in report["projects"]}
    lines = [f"- Each project's own tests ran on Python {listing(pythons)} against {report['library']} {report['old']} "
             f"and {report['new']}, with nothing else changed on purpose."]
    if len(cutoffs) == 1 and None not in cutoffs:
        lines.append(f"- Only packages published before {cutoffs.pop()} were used.")
    if broke:
        fewest = min(p["times_seen"] for p in broke)
        lines.append("- A test counts as broken only if it passed in every run on the old version and failed in every "
                     f"run on the new one. Each failure was seen at least {plural(fewest, 'time')}.")
        lines.append("- One failure can hide another. A project may have more to fix after the first error is gone.")
    lines.append("- Breaks that no test covers do not show up here, so a passing project is not proof that nothing changed.")
    return lines


def write(report, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    saved = {**report, "causes": [{**cause, "names": sorted(cause["names"])} for cause in report["causes"]]}
    (out / "report.json").write_text(json.dumps(saved, indent=2) + "\n")
    (out / "report.md").write_text(render(report))
    return out / "report.md"
