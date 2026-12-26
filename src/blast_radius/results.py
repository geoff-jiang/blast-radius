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
MAX_FOLDER_BYTES = 128 * 1024 * 1024
# Each part starts with a letter or digit, so a name cannot lead outside its folder.
SAFE_NAME = re.compile(r"([A-Za-z0-9][A-Za-z0-9 ._+-]{0,99}/){0,8}[A-Za-z0-9][A-Za-z0-9 ._+-]{0,99}")

# Coding agents load files with these names as instructions, from any folder they read in.
AGENT_INSTRUCTIONS = re.compile(r"(claude|agents|gemini|copilot-instructions|skill)(\..*)?\.md", re.IGNORECASE)


def _may_keep(name):
    return SAFE_NAME.fullmatch(name) and not any(AGENT_INSTRUCTIONS.fullmatch(part) for part in name.split("/"))


def read_output_files(stream, wanted, folder=None):
    """Pick regular files out of a `docker cp out -` tar stream.

    Returns those named in `wanted`, plus the ones in `folder` as "folder/name",
    and the names of anything in `folder` that was left out.
    """
    found, skipped, taken, size = {}, [], 0, 0
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                name = member.name.removeprefix("out/")
                in_folder = bool(folder) and name.startswith(folder + "/")
                if member.offset_data + member.size > MAX_STREAM:
                    if folder:
                        skipped.append(f"{name} and everything after it")
                    break
                if member.isreg() and member.size <= MAX_FILE and name in wanted:
                    found[name] = tar.extractfile(member).read()
                elif in_folder and not member.isdir():
                    if member.isreg() and member.size <= MAX_FILE and taken < MAX_FOLDER_FILES \
                            and size + member.size <= MAX_FOLDER_BYTES \
                            and _may_keep(name.removeprefix(folder + "/")):
                        found[name] = tar.extractfile(member).read()
                        taken, size = taken + 1, size + member.size
                    elif len(skipped) < MAX_FOLDER_FILES:
                        skipped.append(name.removeprefix(folder + "/"))
                if not folder and len(found) == len(wanted):
                    break
    except tarfile.TarError:
        pass
    return found, skipped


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
