import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

from . import __version__, choose, dependents, doctor, labels, saved, telemetry
from .behavior import FROM_PROJECT, explain_script, printable
from .runner import compare, compare_script
from .sandbox import SandboxError
from .sources import SourceError
from .spec import SpecError, load_spec
from .telemetry import TelemetryError


def describe(side, data):
    prepared = data["prepare"]
    version = prepared.get("library_version") or "(unknown version)"
    if prepared["status"] != "ok":
        return [f"  {side}: not tested ({prepared['status']})"]
    lines = []
    for number, run in enumerate(data["runs"], 1):
        counts = run["counts"]
        detail = ", ".join(f"{n} {k}" for k, n in counts.items() if n) if counts else run["status"]
        note = f" [{run['status']}]" if counts and run["status"] != "completed" else ""
        lines.append(f"  {side} {version} run {number}: "
                     f"{detail or 'no tests'}{note} in {run['seconds']}s")
    again = data.get("rechecks")
    if again:
        lines.append(f"  {side} {version} repeated only the tests that disagreed, "
                     f"{len(again)} time{'s' * (len(again) > 1)}, in {sum(run['seconds'] for run in again):.0f}s")
    return lines or [f"  {side}: installed, not tested"]


STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
TITLES = {
    labels.BROKE: "BROKE", labels.FLAKY: "FLAKY", labels.ALREADY_FAILING: "ALREADY FAILING",
    labels.COULD_NOT_TEST: "COULDN'T TEST", labels.UNAFFECTED: "UNAFFECTED"}


def first_line(text, limit=160):
    return printable((text or "").strip().split("\n")[0], limit)


def same_version(result):
    """Installing the wrong thing on one side would make every comparison agree."""
    versions = {side["prepare"].get("library_version") for side in result["sides"].values()}
    if len(result["sides"]) == 2 and len(versions) == 1 and None not in versions:
        return (f"Note: both sides report {result['spec']['library']} {versions.pop()}. If that is not what you "
                "meant, check the spec, and use SETUPTOOLS_SCM_PRETEND_VERSION only in its _FOR_<NAME> form.")
    return None


def other_changes(names):
    return f"  Other packages changed too: {printable(', '.join(names))}"


def explain(verdict, most=5):
    lines = [f"{TITLES[verdict['label']]}: {verdict['dependent']} against {verdict['library']}",
             f"  {verdict['summary']}"]
    if verdict.get("detail"):
        lines.append(f"  {FROM_PROJECT} {first_line(verdict['detail'], 400)}")
    if verdict.get("limits_ignored"):
        lines.append("  This project's own version limits were ignored, so its users may not be able to get the new version yet.")
    if verdict.get("skipped"):
        lines.append(f"  Skipped, so what they cover was not checked: {labels._tests(verdict['skipped'])}.")
    if verdict.get("needed_network"):
        lines.append(f"  At least {verdict['needed_network']} of the tests that fail on both versions need the internet, "
                     "which the sandbox does not have. What they cover was not checked.")
    if verdict["label"] == labels.BROKE:
        if not verdict["confirmed"]:
            lines.append("  Seen in one run only, so it could still be a flaky failure.")
        if verdict["other_packages_changed"]:
            lines.append(other_changes(verdict["other_packages_changed"]))
    shown = {labels.BROKE: "broke", labels.FLAKY: "flaky"}.get(verdict["label"])
    found = verdict["tests"].get(shown, [])
    if found:
        lines.append(f"  {FROM_PROJECT}")
    for test in found[:most]:
        lines.append(f"    {first_line(test['id'].removeprefix('::'))}: {first_line(test['message'])}")
    if len(found) > most:
        lines.append(f"    and {len(found) - most} more in verdict.json")
    gone = verdict["tests"].get("not_compared", [])
    if gone:
        names = ", ".join(first_line(test["id"].removeprefix("::")) for test in gone[:most])
        more = f", and {len(gone) - most} more in verdict.json" if len(gone) > most else ""
        lines.append(f"  Passed on the old version but did not run on the new one {FROM_PROJECT}: {names}{more}")
    return "\n".join(lines)


def show(message):
    print(f"- {message}", file=sys.stderr, flush=True)


def report(send, url, *args):
    """Send timings if asked to. The check is done by now, so a failure here must not spoil it."""
    if url:
        try:
            send(url, *args)
        except Exception as exc:
            show(f"could not send timings to the --telemetry address: {first_line(str(exc), 300)}")


def measured(url, spec, check):
    """Run a check, and count it as an error if it stops without a result."""
    started = time.monotonic()
    try:
        return check(spec)
    except (SpecError, SourceError, SandboxError, OSError) as exc:
        report(telemetry.send_error, url, spec, time.monotonic() - started, exc)
        raise


def stop(number, frame):
    """End as if by an error, so that containers and files are cleaned up."""
    for name in STOP_SIGNALS:  # a second one must not interrupt that
        signal.signal(name, signal.SIG_IGN)
    print("stopping, and removing the containers", file=sys.stderr, flush=True)
    sys.exit(128 + number)


def main(argv=None):
    for name in STOP_SIGNALS:
        if signal.getsignal(name) != signal.SIG_IGN:  # as nohup sets it
            signal.signal(name, stop)
    parser = argparse.ArgumentParser(
        prog="blast-radius", description="Run a project's tests against two versions of a library it uses.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--ca-bundle", default=os.environ.get("BLAST_RADIUS_CA_BUNDLE"),
                        help="extra CA file for the package mirror, if this machine's network inspects TLS")
    parser.add_argument("--telemetry", metavar="URL", default=os.environ.get("BLAST_RADIUS_TELEMETRY"),
                        help="send the timings and outcome of each check to this OpenTelemetry (OTLP/HTTP) endpoint; "
                             "off by default")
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
    for command in (run, script):
        command.add_argument("--fresh", action="store_true",
                             help="install both sides again, even if an earlier run installed the same thing")
    relabel = commands.add_parser("label", help="label saved results again, without running anything")
    relabel.add_argument("results", nargs="+", help="results directories")
    check = commands.add_parser("doctor", help="check that this machine isolates untrusted code")
    check.add_argument("--python", default="3.12")
    find = commands.add_parser("dependents", help="list popular PyPI packages that depend on a library")
    find.add_argument("library", help="its name on PyPI")
    find.add_argument("--top", type=int, default=5000,
                      help="how many of the most downloaded packages to read, up to 15000 (default: 5000)")
    pick = commands.add_parser(
        "choose", help="work out what a release changed, and which popular projects to test because of it")
    pick.add_argument("library", help="its name on PyPI")
    pick.add_argument("--old", required=True, help="the version people have now")
    pick.add_argument("--new", required=True, help="the new version, or the path of a local wheel, source archive or folder")
    pick.add_argument("--new-version", help="the number it will be released as, if a local --new does not say or says another")
    pick.add_argument("--top", type=int,
                      help="how many of the most downloaded packages to look through, up to 15000 "
                           "(default: 5000, and the rest if fewer than 20 of those use the library)")
    pick.add_argument("--add", action="append", default=[], metavar="NAME", help="also look at this PyPI package; can be repeated")
    pick.add_argument("--count", type=int, default=12, help="how many projects to choose (default: 12)")
    pick.add_argument("--out", default="plan", help="folder for plan.json and a draft spec for each project (default: plan)")
    tidy = commands.add_parser("clean", help="remove containers and files left by a run that was killed")
    tidy.add_argument("--all", action="store_true", help="also remove the installed packages kept for later runs")
    args = parser.parse_args(argv)

    try:
        if args.telemetry and args.command in ("run", "script", "label"):
            telemetry.require(args.telemetry)
        if args.command == "doctor":
            checks = doctor.run(args.python, args.ca_bundle)
            for name, ok, detail in checks:
                print(f"{'ok  ' if ok else 'FAIL'} {name}" + ("" if ok else f"  ({detail})"))
            return 0 if all(ok for _, ok, _ in checks) else 1
        if args.command == "clean":
            count = saved.clean(args.all)
            print(f"removed {count} leftover containers, volumes, networks and folders")
            return 0
        if args.command == "choose":
            plan = choose.make_plan(args.library, args.old, args.new, args.new_version, args.top, args.add,
                                    args.count, args.out, args.ca_bundle, show)
            print(choose.explain(plan))
            print(f"Plan and draft specs: {args.out}")
            return 0
        if args.command == "dependents":
            found, unread, total = dependents.find(args.library, args.top, show)
            for project in found:
                print(printable(f"{project['rank']}  {project['name']} {project['version']}  "
                                f"{' | '.join(project['requirements'])}"))
            print(f"{len(found)} of the {total} most downloaded packages depend on {args.library}"
                  + (f"; {unread} could not be read" if unread else ""))
            return 0
        if args.command == "label":
            for directory in args.results:
                try:
                    verdict = labels.label_directory(directory)
                    result = json.loads((Path(directory) / "result.json").read_text())
                except (OSError, ValueError, KeyError) as exc:
                    print(f"error: {directory} is not a finished run: {exc!r}", file=sys.stderr)
                    return 2
                print(explain(verdict))
                report(telemetry.send, args.telemetry, result, verdict)
            return 0
        if args.repeats < 1:
            parser.error("--repeats must be at least 1")
        if args.command == "script":
            out, result, ran = measured(args.telemetry, load_spec(args.spec), lambda spec: compare_script(
                spec, args.script, args.out, args.repeats, args.ca_bundle, progress=show, fresh=args.fresh))
            report(telemetry.send, args.telemetry, result)
            print(explain_script(result, ran))
            others = labels.other_packages(result)
            if others:
                print(other_changes(others))
            if note := same_version(result):
                print(note)
            print(f"Results: {out}")
            return 0
        out, result = measured(args.telemetry, load_spec(args.spec), lambda spec: compare(
            spec, args.out, args.repeats, args.ca_bundle, progress=show, confirm=args.confirm,
            fresh=args.fresh))
    except (SpecError, SourceError, SandboxError, TelemetryError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"{result['spec']['dependent']} against {result['spec']['library']}")
    for side in ("old", "new"):
        print("\n".join(describe(side, result["sides"][side])))
    verdict = labels.label_directory(out)
    print(explain(verdict))
    if note := same_version(result):
        print(note)
    print(f"Results: {out}")
    report(telemetry.send, args.telemetry, result, verdict)
    return 0
