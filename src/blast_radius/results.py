"""Read what a sandbox left behind.

Everything here was written by untrusted code, so files are read out of a tar
stream (never opened by path on the host) and are capped in size.
"""
import tarfile
import xml.etree.ElementTree as ET

MAX_FILE = 64 * 1024 * 1024


def read_output_files(stream, wanted):
    """Pick regular files named in `wanted` out of a `docker cp out -` tar stream."""
    found = {}
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                name = member.name.removeprefix("out/")
                if name in wanted and member.isreg() and member.size <= MAX_FILE:
                    found[name] = tar.extractfile(member).read()
                if len(found) == len(wanted):
                    break
    except tarfile.TarError:
        pass
    return found


def _read_xml(data):
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        return None
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        return None


def _test_id(case):
    return f"{case.get('classname', '')}::{case.get('name', '')}"


def parse_tracebacks(data):
    """Map the id of each failed test in a pytest report to its traceback."""
    root = _read_xml(data)
    found = {}
    for case in root.iter("testcase") if root is not None else ():
        for child in case:
            if child.tag in ("failure", "error"):
                found.setdefault(_test_id(case), child.text or "")
    return found


def parse_junit(data):
    """Return [{id, outcome, seconds, message}], or None if it is not a usable report."""
    root = _read_xml(data)
    if root is None:
        return None
    tests = []
    for case in root.iter("testcase"):
        outcome, message = "passed", None
        for child in case:
            if child.tag in ("failure", "error", "skipped"):
                kind = {"failure": "failed", "error": "error", "skipped": "skipped"}[child.tag]
                # A test can fail and then also error in teardown: keep the first.
                if outcome == "passed":
                    outcome = kind
                    message = child.get("message") or ""
                    if message == "collection failure":  # the cause is only in the traceback
                        causes = [line[1:].strip() for line in (child.text or "").splitlines()
                                  if line.startswith("E ")]
                        message = causes[-1] if causes else message
                    message = message[:2000]
        try:
            seconds = float(case.get("time", 0))
        except ValueError:
            seconds = 0.0
        tests.append({
            "id": _test_id(case),
            "outcome": outcome, "seconds": seconds, "message": message,
        })
    return tests


def count_outcomes(tests):
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    for test in tests:
        counts[test["outcome"]] += 1
    return counts


def parse_freeze(text):
    """Map package name to its pin, from `uv pip freeze` output."""
    packages = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("-e "):
            packages["(editable)"] = line
        elif " @ " in line:
            name, _, pin = line.partition(" @ ")
            packages[name] = pin
        elif "==" in line:
            name, _, pin = line.partition("==")
            packages[name] = pin
    return packages


def environment_changes(old, new):
    """Every package whose version differs between the two sides."""
    return {name: {"old": old.get(name), "new": new.get(name)}
            for name in sorted(old.keys() | new.keys()) if old.get(name) != new.get(name)}
