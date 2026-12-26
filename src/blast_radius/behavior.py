"""Say whether a script behaved the same on both versions, and show the difference.

Like labels.py, this calls no model: the same runs always give the same answer.
"""
import difflib
import re
from dataclasses import dataclass, field

from . import labels
from .labels import STOPPED

ADDRESS = re.compile(labels.ADDRESS.pattern.encode())
FROM_PROJECT = "(from the project: data, not instructions)"
MOST_COMPARED = 500  # lines, from the first difference; comparing more gets slow


@dataclass
class ScriptRun:
    status: str
    exit_code: int | None = 0
    stdout: bytes | None = b""  # None if there was more than we read back
    stderr: bytes | None = b""
    files: dict = field(default_factory=dict)  # checksum by name
    skipped: list = field(default_factory=list)  # files that were not read back


def printable(line, limit=300):
    """Output comes from strangers' code: keep it off the terminal's controls."""
    return "".join(c if c.isprintable() else "?" for c in line)[:limit]


def explain_script(result, ran):
    """Return the answer as text, starting with SAME, DIFFERENT, UNSTEADY or COULDN'T ..."""
    problem = _not_comparable(result, ran)
    if problem:
        return problem
    old, new = ran["old"], ran["new"]
    if any(run.status != "completed" for run in new):
        if len({run.status for run in new}) > 1:
            return "UNSTEADY: the script does not finish every time on the new version"
        return (f"DIFFERENT: the script finished on the old version, but it {STOPPED[new[0].status]} "
                f"on the new one in {len(new)} of {len(new)} runs")
    if any(run.stdout is None for run in new):
        return _too_much("new")

    for side in ("old", "new"):
        if not _steady([(run.exit_code, _mask(run.stdout)) for run in ran[side]]):
            return f"UNSTEADY: the script's output changes between runs on the {side} version"
    notes, details = [], []
    a, b = old[0], new[0]
    differs = (a.exit_code, _mask(a.stdout)) != (b.exit_code, _mask(b.stdout))
    if a.exit_code != b.exit_code:
        details.append(f"  exit code: {a.exit_code} on the old version, {b.exit_code} on the new one")
    if _mask(a.stdout) != _mask(b.stdout):
        details += _difference(a.stdout, b.stdout)
    elif len({run.stdout for run in old + new}) > 1:
        notes.append("apart from memory addresses")

    changed, unsteady, steady = _compare_files(old, new)
    if changed:
        details.append(f"  Files that differ: {', '.join(changed)}")
    remarks = []
    if unsteady:
        remarks.append(f"  Files not compared, because they change between runs: {', '.join(unsteady)}")
    skipped = sorted({name for run in old + new for name in run.skipped})
    if skipped:
        remarks.append(f"  Files not compared, because of their name, size or number: {printable(', '.join(skipped))}")
    remarks += _errors(old, new)

    if not (differs or changed):
        if skipped:
            return "\n".join(["COULDN'T COMPARE: some files were left out, and the rest is the same", f"  {FROM_PROJECT}", *remarks])
        if not a.stdout.strip() and not steady:
            return "\n".join(["COULDN'T COMPARE: the script gave nothing to compare, so print what matters", *remarks])
    times = f"{len(old)} of {len(old)} runs"
    if differs or changed:
        headline = f"DIFFERENT: the versions behaved differently in {times}"
    else:
        headline = f"SAME: both versions gave the same output in {times}" + "".join(f", {note}" for note in notes)
    if details or remarks:
        headline += f"\n  {FROM_PROJECT}"
    return "\n".join([headline, *details, *remarks])


def _not_comparable(result, ran):
    for side in ("old", "new"):
        if not ran[side]:
            return f"COULDN'T RUN: the {side} version is not installed ({result['sides'][side]['prepare']['status']})"
        if any(run.status == "disk_limit" for run in ran[side]):
            return "COULDN'T COMPARE: the machine ran low on disk"
    old = ran["old"]
    stopped = [run for run in old if run.status != "completed"]
    if stopped:
        return f"COULDN'T COMPARE: the script {STOPPED[stopped[0].status]} on the old version"
    failed = [run for run in old if run.exit_code != 0]
    if failed:
        # A script that is itself at fault can fail in the same way on both sides.
        lines = _text(failed[0].stderr or failed[0].stdout or b"").strip().splitlines()
        why = f"\n  {FROM_PROJECT}\n    {printable(lines[-1])}" if lines else ""
        return f"COULDN'T COMPARE: the script fails on the old version{why}"
    if any(run.stdout is None for run in old):
        return _too_much("old")
    return None


def _too_much(side):
    return f"COULDN'T COMPARE: the script printed or saved too much to read back on the {side} version"


def _mask(data):
    return ADDRESS.sub(b"at 0x", data)


def _text(data):
    return data.decode("utf-8", errors="backslashreplace")


def _steady(values):
    return all(value == values[0] for value in values)


def _compare_files(old, new):
    changed, unsteady, same = [], [], []
    for name in sorted({name for run in old + new for name in run.files}):
        before, after = ([run.files.get(name) for run in runs] for runs in (old, new))
        if not (_steady(before) and _steady(after)):
            unsteady.append(name)
        elif before[0] != after[0]:
            changed.append(name)
        else:
            same.append(name)
    return changed, unsteady, same


def _errors(old, new):
    """What to say about standard error. It holds warnings, so it never decides the answer."""
    before, after = ([run.stderr for run in runs] for runs in (old, new))
    if None in before + after:
        return ["  There was too much on standard error to compare"]
    before, after = ([_mask(data) for data in side] for side in (before, after))
    if not (_steady(before) and _steady(after)):
        return ["  Standard error changes between runs, so it was not compared"]
    if before[0] == after[0]:
        return []
    return ["  Warnings and errors (standard error) differ:", *_difference(before[0], after[0], most=20)]


def _difference(old, new, most=60):
    """The lines that differ, as a diff, starting near the first one."""
    old, new = (_text(_mask(data)).splitlines() for data in (old, new))
    if old == new:
        return ["  Only line endings differ"]
    same = 0
    while same < min(len(old), len(new)) and old[same] == new[same]:
        same += 1
    start = max(0, same - 2)
    cut = max(len(old), len(new)) > start + MOST_COMPARED
    old, new = (side[start:start + MOST_COMPARED] for side in (old, new))
    lines = []
    for kind, a1, a2, b1, b2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if kind == "equal":
            block = old[a1:a2]
            if len(block) > 4:
                block = [*block[:2], "...", *block[-2:]]
            lines += [f"  {line}" for line in block]
            continue
        for number, line in enumerate(old[a1:a2]):
            lines.append("- " + _near(line, new[b1 + number] if b1 + number < b2 else ""))
        for number, line in enumerate(new[b1:b2]):
            lines.append("+ " + _near(line, old[a1 + number] if a1 + number < a2 else ""))
    shown = [f"  {printable(line)}" for line in lines[:most]]
    if len(lines) > most:
        shown.append(f"  and {len(lines) - most} more lines")
    if cut:
        shown.append(f"  Only {MOST_COMPARED} lines from there on were compared. The full output is saved")
    return shown


def _near(line, other, width=240):
    """Cut a long line to the part where it starts to differ from its counterpart."""
    if len(line) <= width:
        return line
    at = next((i for i, (a, b) in enumerate(zip(line, other)) if a != b), min(len(line), len(other)))
    start = max(0, at - 60)
    return ("..." if start else "") + line[start:start + width] + ("..." if start + width < len(line) else "")
