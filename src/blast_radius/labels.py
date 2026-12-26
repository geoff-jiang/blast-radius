"""Decide what a comparison shows: broke, flaky, already failing, couldn't test, or unaffected.

Tests are compared one by one, because a project whose own suite is not clean
can still show a real break. A test counts as broken only if it passed in every
old run and failed in every new one. No model is involved: the same results
always give the same label.

A run covers the whole suite. A recheck repeats only the tests that disagreed,
which is much faster but not quite the same: a test can depend on the ones that
ran before it. So a recheck can confirm what the whole suite showed, or show that
a test is random, but it cannot overrule the whole suite.
"""
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

VERDICT_VERSION = 2
BROKE = "broke"
FLAKY = "flaky"
ALREADY_FAILING = "already_failing"
COULD_NOT_TEST = "could_not_test"
UNAFFECTED = "unaffected"
LABELS = (BROKE, FLAKY, ALREADY_FAILING, COULD_NOT_TEST, UNAFFECTED)

BAD = {"failed", "error"}
STOPPED = {"timeout": "ran out of time", "killed": "was killed, usually for running out of memory"}
# What a test says when it needed the internet, which the sandbox does not have.
NO_NETWORK = re.compile(
    r"name resolution|Name or service not known|nodename nor servname|getaddrinfo failed|NameResolutionError|"
    r"Network is unreachable|No address associated with hostname|Cannot connect to host|Could not resolve host", re.IGNORECASE)
PYTEST_CRASH = "pytest::internal"  # how pytest reports its own crash
ADDRESS = re.compile(r"\bat 0x[0-9a-fA-F]+")  # as Python prints them; other numbers mean something


def load(directory):
    """Read a results directory. Returns (result, tests), where tests[side] has one entry per run.

    If tests were rechecked, tests["old_rechecks"] and tests["new_rechecks"] hold those.
    """
    directory = Path(directory)
    result = json.loads((directory / "result.json").read_text())
    return result, load_tests(directory, result)


def load_tests(directory, result):
    tests = {}
    for side, data in result["sides"].items():
        for kind, key in (("runs", side), ("rechecks", f"{side}_rechecks")):
            if kind == "rechecks" and kind not in data:
                continue
            tests[key] = []
            for number, run in enumerate(data[kind], 1):
                path = Path(directory) / side / kind / str(number) / "tests.json"
                tests[key].append(json.loads(path.read_text()) if run["counts"] is not None else None)
    return tests


def label_directory(directory):
    """Label a results directory and save the verdict in it."""
    verdict = label(*load(directory))
    side = {"version_limits": "new", "old_version_limits": "old"}.get(verdict["reason"])
    if side:
        verdict["detail"] = _conflict(Path(directory) / side / "prepare.log")
    (Path(directory) / "verdict.json").write_text(json.dumps(verdict, indent=2) + "\n")
    return verdict


def label(result, tests):
    """Return the verdict for one comparison."""
    spec = result["spec"]
    usable = rechecks_usable(result, tests)
    old, new = (_Side(result["sides"][side], tests[side], tests[f"{side}_rechecks"] if usable else [])
                for side in ("old", "new"))
    rechecked = set(result["rechecked"]) if usable else set()
    verdict = {
        "verdict_version": VERDICT_VERSION,
        "library": spec["library"],
        "dependent": spec["dependent"],
        "label": None,
        "reason": None,
        "summary": None,
        "baseline": old.baseline(),
        "runs": {"old": len(old.runs), "new": len(new.runs)},
        "confirmed": len(old.runs) > 1 and len(new.runs) > 1,
        # If anything else moved too, the library may not be the direct cause.
        "other_packages_changed": other_packages(result),
        "limits_ignored": spec.get("ignore_limits", False),
        "counts": {},
        "tests": {},
    }
    if usable:
        verdict["rechecks"] = len(old.rechecks)
    name, reason, summary, compared = _decide(old, new, spec, rechecked)
    verdict.update(label=name, reason=reason, summary=summary)
    if compared:
        verdict["confirmed"] = min(len(side.reports) + len(side.rechecks) for side in (old, new)) > 1
        verdict["counts"] = {kind: len(found) for kind, found in compared.items()}
        verdict["tests"] = {kind: found for kind, found in compared.items() if kind != "passing"}
        verdict["skipped"] = sum(seen["state"] == "skipped" and set(seen["outcomes"]) == {"skipped"}
                                 for seen in _outcomes(new.reports).values())
        # A project can catch the error and fail differently, so this is a lower bound.
        verdict["needed_network"] = sum(
            bool(NO_NETWORK.search(test["message"] or "")) for test in compared["already_failing"])
    return verdict


def other_packages(result):
    library = _normalize(result["spec"]["library"])
    return sorted(name for name in result.get("environment_changes", {}) if _normalize(name) != library)


def needs_rerun(verdict):
    """Whether the sides disagree in a way that another run could still explain away."""
    return verdict["label"] == BROKE or any(verdict["counts"].get(kind) for kind in ("fixed", "unconfirmed"))


def names_to_recheck(result, tests):
    """Names of the tests worth repeating, or [] if only the whole suite will do."""
    compared = label(result, tests)["tests"]
    disagree = [t for kind in ("broke", "fixed", "no_baseline") for t in compared.get(kind, [])]
    names = {t["id"] for t in disagree}
    if PYTEST_CRASH in names:
        return []
    # A test with a new name was judged by the old cases of the same function.
    renamed = {_function(t["id"]) for t in disagree if not t["old"] and not t["id"].startswith("::")}
    names |= {name for name in _outcomes(tests["old"]) if _function(name) in renamed}
    return sorted(names)


def rechecks_usable(result, tests):
    """Whether every recheck ran to the end and left a report, even one with no tests in it."""
    runs = [tests.get(f"{side}_rechecks") or [None] for side in ("old", "new")]
    return "rechecked" in result and all(
        found is not None and all(test["id"] != PYTEST_CRASH for test in found)
        for side in runs for found in side)


def settled_by_rechecks(result, tests):
    """Whether the rechecks leave nothing that repeating the whole suite should decide."""
    if not rechecks_usable(result, tests):
        return False
    compared = label(result, tests)["tests"]
    if any(not t.get("only_in_full_suite") for t in compared.get("broke", [])):
        return True
    return not compared.get("unconfirmed") and not any(
        t.get("only_in_full_suite") for found in compared.values() for t in found)


def _decide(old, new, spec, rechecked):
    """Return (label, reason, summary, compared tests or None)."""
    for side, data in (("old", old), ("new", new)):
        problem = _not_installed(side, data.prepare, spec)
        if problem:
            return COULD_NOT_TEST, *problem, None
    for side, data in (("old", old), ("new", new)):
        if not data.runs:
            why = "the machine ran low on disk" if data.lost_to_disk else "the tests were never run"
            return COULD_NOT_TEST, f"{side}_not_run", f"No usable run on the {side} version: {why}.", None

    # The old side has to say something before the new side can be judged.
    if old.kinds == {"empty"}:
        return COULD_NOT_TEST, "no_tests", "No tests were found on the old version.", None
    if old.kinds <= set(STOPPED):
        kind = sorted(old.kinds)[0]
        return COULD_NOT_TEST, f"old_{kind}", f"The test suite {STOPPED[kind]} on the old version.", None
    if old.kinds == {"crashed"}:
        return (COULD_NOT_TEST, "suite_fails_on_old",
                "The test suite fails without reporting any tests, even on the old version.", None)
    steady_old = old.kinds in ({"tests"}, {"passed"})

    if "tests" in old.kinds and "tests" in new.kinds:
        return _decide_by_test(old, new, steady_old and new.kinds == {"tests"}, rechecked)

    # From here on, at least one side has only a whole-suite result.
    works = old.baseline() in ("clean", "partial")
    if new.kinds <= {"crashed", *STOPPED}:
        if not steady_old:
            return FLAKY, "suite_unsteady", "The test suite does not finish reliably on the old version.", None
        if not works:
            return COULD_NOT_TEST, "no_passing_tests", "No test passes reliably on the old version.", None
        if "timeout" in new.kinds and max(old.seconds) * 2 > spec["limits"]["test_seconds"]:
            return (COULD_NOT_TEST, "new_timeout", "The test suite ran out of time on the new version, "
                    "and was already close to the limit on the old one.", None)
        if new.kinds == {"crashed"}:
            return BROKE, "suite_fails", "The test suite ran on the old version but cannot run on the new one.", None
        kind = sorted(new.kinds & set(STOPPED))[0]
        return BROKE, f"suite_{kind}", f"The test suite finished on the old version but {STOPPED[kind]} on the new one.", None
    if new.kinds == {"empty"}:
        return COULD_NOT_TEST, "no_tests_on_new", "Tests ran on the old version, but none were found on the new one.", None
    if old.kinds == new.kinds == {"passed"}:
        return UNAFFECTED, "suite_passes", "The test command succeeds on both versions.", None
    if len(old.kinds) > 1 or len(new.kinds) > 1:
        return FLAKY, "suite_unsteady", "The test suite does not finish the same way every time.", None
    return COULD_NOT_TEST, "reports_differ", "Only one version produced a test report, so there is nothing to compare.", None


def _decide_by_test(old, new, steady, rechecked):
    compared = _compare_tests(old, new, rechecked)
    count = {kind: len(found) for kind, found in compared.items()}
    if count["broke"]:
        return BROKE, "tests_fail", _describe_break(compared), compared
    if not steady:
        return FLAKY, "suite_unsteady", "The test suite does not finish the same way every time.", compared
    if count["flaky"] or count["unconfirmed"]:
        return (FLAKY, "tests_unsteady",
                f"{_tests(count['flaky'] + count['unconfirmed'])} gave different results on the same version.", compared)
    # A new-side failure with nothing to compare it to must not pass silently.
    if count["no_baseline"]:
        return (COULD_NOT_TEST, "failures_without_baseline",
                f"{_tests(count['no_baseline'])} failed on the new version but did not run on the old one.", compared)
    if not count["passing"] and (count["already_failing"] or count["fixed"]):
        return (COULD_NOT_TEST, "no_passing_tests",
                "No test passes on both versions, so a break could not show.", compared)
    vanished = _vanished(new, compared)
    if vanished > count["passing"] > 0:
        return (COULD_NOT_TEST, "tests_missing_on_new",
                f"{_tests(vanished)} passed on the old version but did not run on the new one. "
                f"Only {_tests(count['passing'])} passed on both.", compared)
    if count["already_failing"]:
        return (ALREADY_FAILING, "same_failures",
                f"{_tests(count['already_failing'])} failed on both versions, and nothing new failed. "
                f"{_tests(count['passing'])} passed on both.", compared)
    if not count["passing"]:
        return (COULD_NOT_TEST, "nothing_in_common", "No test ran on both versions.", compared)
    summary = f"{_tests(count['passing'])} passed on both versions."
    if count["not_compared"]:
        summary += f" {_tests(count['not_compared'])} passed on the old version but did not run on the new one."
    return UNAFFECTED, "tests_pass", summary, compared


def _vanished(new, compared):
    """How many tests passed before and are gone, not counting those that only have a new name."""
    still_there = {_function(name) for name, seen in _outcomes(new.reports).items() if seen["state"] == "pass"}
    return sum(_function(test["id"]) not in still_there for test in compared["not_compared"])


def _compare_tests(old_side, new_side, rechecked):
    old, new = _outcomes(old_side.reports), _outcomes(new_side.reports)
    old_again, new_again = _outcomes(old_side.rechecks), _outcomes(new_side.rechecks)
    one_run = min(len(old_side.reports), len(new_side.reports)) == 1
    states_by_function = defaultdict(set)
    for test, seen in old.items():
        states_by_function[_function(test)].add(seen["state"])
    compared = {kind: [] for kind in (
        "broke", "flaky", "unconfirmed", "already_failing", "fixed", "no_baseline", "not_compared", "passing")}
    absent = {"state": "absent", "outcomes": {}, "message": None}
    for test in sorted(old.keys() | new.keys()):
        before, after = old.get(test, absent), new.get(test, absent)
        kind = _kind(test, before["state"], after["state"], states_by_function)
        only_in_full_suite = False
        if test in rechecked:
            before_again, after_again = old_again.get(test, absent), new_again.get(test, absent)
            same = (before["state"], after["state"]) == (before_again["state"], after_again["state"])
            if "mixed" in (before_again["state"], after_again["state"]):
                kind = "flaky"
            elif not same and kind != "flaky":
                # Steady alone, but not what the whole suite showed. Either it
                # depends on other tests or it is random: more whole runs will tell.
                if one_run:
                    kind = "unconfirmed"
                else:
                    only_in_full_suite = True
            if not only_in_full_suite:
                before, after = _add(before, before_again), _add(after, after_again)
        if kind == "passing":
            compared[kind].append(test)
        elif kind:
            compared[kind].append({"id": test, "old": before["outcomes"], "new": after["outcomes"],
                                   "message": after["message"] or before["message"]})
            if only_in_full_suite:
                compared[kind][-1]["only_in_full_suite"] = True
    return compared


def _add(run, again):
    """Outcomes over whole runs and rechecks together."""
    return {**run, "outcomes": dict(Counter(run["outcomes"]) + Counter(again["outcomes"])),
            "message": run["message"] or again["message"]}


def _kind(test, before, after, states_by_function):
    if "mixed" in (before, after):
        return "flaky"
    if after == "fail":
        if before in ("pass", "fail"):
            return "broke" if before == "pass" else "already_failing"
        if before == "absent":
            # A file that fails to import is reported under its own name, which
            # the old side lacks because there the file loaded.
            if test.startswith("::") or test == PYTEST_CRASH:
                return "broke"
            # Parameters can contain the library's version, so fall back to the
            # test function if all its other cases passed.
            if states_by_function.get(_function(test)) == {"pass"}:
                return "broke"
        return "no_baseline"
    if before == "fail":
        return "fixed" if after == "pass" else None
    if before == "pass":
        return "passing" if after == "pass" else "not_compared"
    return None


def _outcomes(runs):
    """Summarize each test over the runs of one side."""
    seen = defaultdict(list)
    messages = {}
    for run in runs:
        this_run = {}
        for test in run:
            # Memory addresses in parameters would give a test a new name every run.
            name = ADDRESS.sub("at 0x", test["id"])
            # One name can appear twice, for example when teardown fails too: keep the worst.
            if name not in this_run or test["outcome"] in BAD:
                this_run[name] = test["outcome"]
            if test["outcome"] in BAD:
                messages.setdefault(name, test["message"])
        for name, outcome in this_run.items():
            seen[name].append(outcome)
    summary = {}
    for name, outcomes in seen.items():
        bad = sum(outcome in BAD for outcome in outcomes)
        if bad == len(runs):
            state = "fail"
        elif bad:
            state = "mixed"
        elif outcomes.count("passed") == len(runs):
            state = "pass"
        else:
            state = "skipped"  # in at least one run, or missing from one
        summary[name] = {"state": state, "outcomes": dict(Counter(outcomes)), "message": messages.get(name)}
    return summary


def _describe_break(compared):
    files = [t for t in compared["broke"] if t["id"].startswith("::")]
    tests = len(compared["broke"]) - len(files)
    parts = []
    if tests:
        parts.append(f"{_tests(tests)} passed on the old version and failed on the new one.")
    if files:
        parts.append(f"{len(files)} test file{'s' * (len(files) > 1)} could not be loaded on the new version.")
        if compared["not_compared"]:
            parts.append(f"{_tests(len(compared['not_compared']))} that passed before did not run.")
    alone = sum(t.get("only_in_full_suite", False) for t in compared["broke"])
    if alone:
        parts.append(f"{alone} of these did so only as part of the whole suite, not when repeated without it.")
    if compared["unconfirmed"]:
        parts.append(f"{_tests(len(compared['unconfirmed']))} also differed, but not when repeated without the whole suite.")
    if compared["already_failing"]:
        parts.append(f"{_tests(len(compared['already_failing']))} already failed on the old version.")
    return " ".join(parts)


def _not_installed(side, prepare, spec):
    status = prepare["status"]
    if status == "ok":
        return None
    if status == "resolve_conflict":
        if side == "new":
            return ("version_limits", f"Version limits, in this project or something it depends on, "
                                      f"rule out the new {spec['library']}.")
        return "old_version_limits", f"The project cannot be installed with the old {spec['library']}: version limits conflict."
    what = {
        "source_failed": "the project's source could not be unpacked",
        "resolve_failed": "its dependencies could not be worked out",
        "install_failed": "installation failed",
        "timeout": "installation ran out of time",
        "killed": "installation was killed, usually for running out of memory",
        "disk_limit": "the machine ran low on disk during installation",
    }.get(status, f"preparation ended with {status}")
    return f"{side}_{status}", f"On the {side} version, {what}."


class _Side:
    def __init__(self, data, tests, rechecks=()):
        self.prepare = data["prepare"]
        self.rechecks = list(rechecks)
        pairs = [(run, found) for run, found in zip(data["runs"], tests, strict=True)
                 if found or run["status"] != "disk_limit"]  # says something about the machine, not the project
        self.lost_to_disk = len(pairs) < len(data["runs"])
        self.runs = [run for run, _ in pairs]
        self.seconds = [run["seconds"] for run in self.runs]
        self.kinds = {_run_kind(run, found) for run, found in pairs}
        self.reports = [found for run, found in pairs if _run_kind(run, found) == "tests"]

    def baseline(self):
        """How much of this side works: clean, partial, none, or unknown if it never ran."""
        if not self.runs or self.kinds <= {"empty", *STOPPED}:
            return "unknown"
        if self.kinds == {"passed"}:
            return "clean"
        states = {test["state"] for test in _outcomes(self.reports).values()}
        states |= {"mixed" for test in _outcomes(self.rechecks).values() if test["state"] == "mixed"}
        if "pass" not in states:
            return "none"
        return "clean" if self.kinds == {"tests"} and not states & {"fail", "mixed"} else "partial"


def _run_kind(run, tests):
    # pytest writes its report after the last test, so a report is complete even
    # if something the tests left behind then kept the process from exiting.
    if tests:
        return "tests"
    if run["status"] in STOPPED:
        return run["status"]
    if tests is None:
        return "passed" if run["exit_code"] == 0 else "crashed"
    # pytest exits 5 when it finds no tests. There is no exit code when a run
    # reported and then had to be stopped because something was still running.
    return "empty" if run["exit_code"] in (0, 5, None) else "crashed"


def _normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _function(test):
    return test.split("[", 1)[0]


def _conflict(log):
    """The resolver's own account of which limits conflict."""
    if not log.exists():
        return None
    _, found, account = log.read_text(errors="replace").rpartition("No solution found")
    lines = [line.strip() for line in account.splitlines()[1:]]
    return " ".join(line for line in lines if line).removeprefix("cause: ")[:2000] if found else None


def _tests(number):
    return f"{number} test{'' if number == 1 else 's'}"
