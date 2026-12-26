"""Read what a sandbox left behind.

Everything here was written by untrusted code, so files are read out of a tar
stream (never opened by path on the host) and are capped in size.
"""
import math
import re
import tarfile
import xml.etree.ElementTree as ET

MAX_FILE = 64 * 1024 * 1024
MAX_STREAM = 1024 * 1024 * 1024  # stop reading here, so a huge sparse file cannot keep us busy
MAX_FOLDER_FILES = 200
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def read_output_files(stream, wanted, folder=None):
    """Pick regular files out of a `docker cp out -` tar stream.

    Those named in `wanted`, and up to MAX_FOLDER_FILES directly inside `folder`
    that have plain names. The latter are returned as "folder/name".
    """
    found, extra = {}, 0
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                if member.offset_data + member.size > MAX_STREAM:
                    break
                name = member.name.removeprefix("out/")
                if not member.isreg() or member.size > MAX_FILE:
                    continue
                if name in wanted:
                    found[name] = tar.extractfile(member).read()
                elif folder and extra < MAX_FOLDER_FILES and name.startswith(folder + "/") \
                        and SAFE_NAME.fullmatch(name.removeprefix(folder + "/")):
                    found[name] = tar.extractfile(member).read()
                    extra += 1
                if not folder and len(found) == len(wanted):
                    break
    except tarfile.TarError:
        pass
    return found


def _read_xml(data):
    try:
        # Decoded here, so that the report cannot choose an encoding that hides something from us.
        text = data.decode("utf-8-sig")
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            return None
        return ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return None


def _test_id(case):
    return f"{case.get('classname', '')}::{case.get('name', '')}"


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
        if not math.isfinite(seconds):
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
