import argparse
import difflib
import os
import sys
from importlib.metadata import version

from . import doctor, labels
from .runner import compare, compare_script, normalize
from .sandbox import SandboxError
from .sources import SourceError
from .spec import SpecError, load_spec


def describe(side, data):
    prepared = data["prepare"]
    if prepared["status"] != "ok":
        return [f"  {side}: not tested ({prepared['status']})"]
    lines = []
    for number, run in enumerate(data["runs"], 1):
        counts = run["counts"]
        detail = ", ".join(f"{n} {k}" for k, n in counts.items() if n) if counts else run["status"]
        note = f" [{run['status']}]" if counts and run["status"] != "completed" else ""
        lines.append(f"  {side} {prepared['library_version']} run {number}: "
                     f"{detail or 'no tests'}{note} in {run['seconds']}s")
    again = data.get("rechecks")
    if again:
        lines.append(f"  {side} {prepared['library_version']} repeated only the tests that disagreed, "
                     f"{len(again)} time{'s' * (len(again) > 1)}, in {sum(run['seconds'] for run in again):.0f}s")
    return lines or [f"  {side}: installed, not tested"]


TITLES = {
    labels.BROKE: "BROKE", labels.FLAKY: "FLAKY", labels.ALREADY_FAILING: "ALREADY FAILING",
    labels.COULD_NOT_TEST: "COULDN'T TEST", labels.UNAFFECTED: "UNAFFECTED"}


def printable(text, limit=160):
    """Test names and messages come from strangers' code: keep them off the terminal's controls."""
    return printable_line((text or "").strip().split("\n")[0], limit)


def printable_line(line, limit=300):
    return "".join(c if c.isprintable() else "?" for c in line)[:limit]


def explain(verdict, most=5):
    lines = [f"{TITLES[verdict['label']]}: {verdict['dependent']} against {verdict['library']}",
             f"  {verdict['summary']}"]
    if verdict.get("detail"):
        lines.append(f"  {printable(verdict['detail'], 400)}")
    if verdict["label"] == labels.BROKE:
        if not verdict["confirmed"]:
            lines.append("  Seen in one run only, so it could still be a flaky failure.")
        if verdict["other_packages_changed"]:
            lines.append(f"  Other packages changed too: {printable(', '.join(verdict['other_packages_changed']))}")
    shown = {labels.BROKE: "broke", labels.FLAKY: "flaky"}.get(verdict["label"])
    found = verdict["tests"].get(shown, [])
    for test in found[:most]:
        lines.append(f"    {printable(test['id'].removeprefix('::'))}: {printable(test['message'])}")
    if len(found) > most:
        lines.append(f"    and {len(found) - most} more in verdict.json")
    return "\n".join(lines)


def explain_script(result, outputs, most=60):
    """Say whether a script printed the same on both sides, and show the difference."""
    for side in ("old", "new"):
        if not outputs[side]:
            return f"COULDN'T RUN: the {side} version is not installed ({result['sides'][side]['prepare']['status']})"
        if any(run["status"] != "completed" for run in result["sides"][side]["script"]):
            return f"COULDN'T COMPARE: the script did not finish on the {side} version"
    if any(run["exit_code"] != 0 for run in result["sides"]["old"]["script"]):
        # A script that is itself at fault can fail in the same way on both sides.
        last = (outputs["old"][0].strip().splitlines() or [""])[-2:][0]
        return f"COULDN'T COMPARE: the script fails on the old version: {printable(last)}"
    for side in ("old", "new"):
        if len(set(outputs[side])) > 1:
            return f"UNSTEADY: the script's output changes between runs on the {side} version"
    old, new = outputs["old"][0], outputs["new"][0]
    times = f"{len(outputs['old'])} of {len(outputs['old'])} runs"
    if old == new:
        return f"SAME: both versions gave the same output in {times}"
    diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "old", "new", lineterm="", n=2))
    lines = [f"DIFFERENT: the versions gave different output in {times}"]
    lines += ["  " + printable_line(line) for line in diff[:most]]
    if len(diff) > most:
        lines.append(f"  and {len(diff) - most} more lines")
    others = sorted(name for name in result["environment_changes"]
                    if normalize(name) != normalize(result["spec"]["library"]))
    if others:
        lines.append(f"  Other packages changed too: {printable(', '.join(others))}")
    return "\n".join(lines)


def show(message):
    print(f"- {message}", file=sys.stderr, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="blast-radius", description="Run a project's tests against two versions of a library it uses.")
    parser.add_argument("--version", action="version", version=version("blast-radius"))
    parser.add_argument("--ca-bundle", default=os.environ.get("BLAST_RADIUS_CA_BUNDLE"),
                        help="extra CA file for the package mirror, if this machine's network inspects TLS")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="compare old and new for one dependent")
    run.add_argument("spec", help="path to a JSON spec")
    run.add_argument("--out", default="results", help="where to save raw results (default: results)")
    run.add_argument("--repeats", type=int, default=1, help="test runs per side (default: 1)")
    run.add_argument("--confirm", type=int, default=5,
                     help="if the sides disagree, repeat those tests until each has run this many times per side (default: 5)")
    script = commands.add_parser("script", help="run one Python script on both versions and compare what it prints")
    script.add_argument("spec", help="path to a JSON spec")
    script.add_argument("script", help="path to the script; the project and library are installed for it")
    script.add_argument("--out", default="results", help="where to save raw results (default: results)")
    script.add_argument("--repeats", type=int, default=5, help="runs per side (default: 5)")
    relabel = commands.add_parser("label", help="label saved results again, without running anything")
    relabel.add_argument("results", nargs="+", help="results directories")
    check = commands.add_parser("doctor", help="check that this machine isolates untrusted code")
    check.add_argument("--python", default="3.12")
    args = parser.parse_args(argv)

    try:
        if args.command == "doctor":
            checks = doctor.run(args.python, args.ca_bundle)
            for name, ok, detail in checks:
                print(f"{'ok  ' if ok else 'FAIL'} {name}" + ("" if ok else f"  ({detail})"))
            return 0 if all(ok for _, ok, _ in checks) else 1
        if args.command == "label":
            for directory in args.results:
                try:
                    print(explain(labels.label_directory(directory)))
                except (OSError, ValueError, KeyError) as exc:
                    print(f"error: {directory} is not a finished run: {exc!r}", file=sys.stderr)
                    return 2
            return 0
        if args.repeats < 1:
            parser.error("--repeats must be at least 1")
        if args.command == "script":
            out, result, outputs = compare_script(
                load_spec(args.spec), args.script, args.out, args.repeats, args.ca_bundle, progress=show)
            print(explain_script(result, outputs))
            print(f"Results: {out}")
            return 0
        out, result = compare(load_spec(args.spec), args.out, args.repeats, args.ca_bundle,
                              progress=show, confirm=args.confirm)
    except (SpecError, SourceError, SandboxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"{result['spec']['dependent']} against {result['spec']['library']}")
    for side in ("old", "new"):
        print("\n".join(describe(side, result["sides"][side])))
    print(explain(labels.label_directory(out)))
    print(f"Results: {out}")
    return 0
