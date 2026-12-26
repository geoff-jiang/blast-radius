"""End to end, in real sandboxes. Skipped where Docker or gVisor is missing."""
import json
import os
import shutil
from pathlib import Path

import pytest

from blast_radius import doctor
from blast_radius.cli import explain_script
from blast_radius.labels import label_directory
from blast_radius.runner import compare, compare_script
from blast_radius.sandbox import SandboxError, docker, require_gvisor
from blast_radius.spec import load_spec

TOY = Path(__file__).parent.parent / "examples" / "toy"
CA = os.environ.get("BLAST_RADIUS_CA_BUNDLE")

try:
    require_gvisor()
    missing = None
except SandboxError as exc:
    missing = str(exc)
pytestmark = [pytest.mark.docker, pytest.mark.skipif(missing is not None, reason=str(missing))]


def outcomes(out, side):
    return {t["id"].split("::")[1]: t["outcome"]
            for t in json.loads((out / side / "runs" / "1" / "tests.json").read_text())}


def test_break_shows_only_on_the_new_side(tmp_path):
    out, result = compare(load_spec(TOY / "breaks.json"), tmp_path, ca_bundle=CA, confirm=2)
    verdict = label_directory(out)
    assert (verdict["label"], verdict["confirmed"]) == ("broke", True)
    assert outcomes(out, "old") == {
        "test_welcome": "passed", "test_alarm": "passed", "test_every_run_starts_clean": "passed"}
    assert outcomes(out, "new") == {
        "test_welcome": "passed", "test_alarm": "failed", "test_every_run_starts_clean": "passed"}
    assert list(result["environment_changes"]) == ["br-toylib"]
    for side, count in (("old", "passed"), ("new", "failed")):
        assert len(result["sides"][side]["runs"]) == 1
        (again,) = result["sides"][side]["rechecks"]  # only the test that disagreed
        assert {k: n for k, n in again["counts"].items() if n} == {count: 1}


def edited(tmp_path, tests):
    """The toy project that breaks, with other tests."""
    shutil.copytree(TOY / "breaks", tmp_path / "breaks")
    (tmp_path / "breaks" / "tests" / "test_it.py").write_text(tests)
    spec = load_spec(TOY / "breaks.json")
    spec.source = {"path": str(tmp_path / "breaks")}
    return spec


def test_break_that_needs_the_whole_suite_is_still_found(tmp_path):
    spec = edited(tmp_path, """
import importlib.metadata
seen = []
def test_first():
    seen.append(importlib.metadata.version("br-toylib"))
def test_second():
    assert seen != ["2.0"]
""")
    out, result = compare(spec, tmp_path / "out", ca_bundle=CA, confirm=2)
    verdict = label_directory(out)
    assert (verdict["label"], verdict["confirmed"]) == ("broke", True)
    assert verdict["tests"]["broke"][0]["only_in_full_suite"]
    assert [len(result["sides"]["new"][kind]) for kind in ("runs", "rechecks")] == [2, 1]


def test_file_that_does_not_load_is_confirmed_without_the_whole_suite(tmp_path):
    spec = edited(tmp_path, """
import importlib.metadata
if importlib.metadata.version("br-toylib") == "2.0":
    raise ImportError("gone")
def test_first(): pass
""")
    out, result = compare(spec, tmp_path / "out", ca_bundle=CA, confirm=2)
    verdict = label_directory(out)
    assert (verdict["label"], verdict["confirmed"]) == ("broke", True)
    assert [len(result["sides"]["new"][kind]) for kind in ("runs", "rechecks")] == [1, 1]


def test_unaffected_project_matches(tmp_path):
    out, result = compare(load_spec(TOY / "unaffected.json"), tmp_path, ca_bundle=CA, confirm=3)
    assert label_directory(out)["label"] == "unaffected"
    assert len(result["sides"]["new"]["runs"]) == 1  # nothing to confirm
    assert outcomes(out, "old") == outcomes(out, "new") == {"test_welcome": "passed"}


def test_version_cap_is_recorded_and_baseline_still_runs(tmp_path):
    out, result = compare(load_spec(TOY / "capped.json"), tmp_path, ca_bundle=CA)
    assert result["sides"]["new"] == {
        "prepare": {**result["sides"]["new"]["prepare"], "status": "resolve_conflict"}, "runs": []}
    assert outcomes(out, "old") == {"test_welcome": "passed"}
    verdict = label_directory(out)
    assert (verdict["reason"], verdict["baseline"]) == ("version_limits", "clean")
    assert "br-toylib" in verdict["detail"]


def test_finished_run_that_never_exits_is_stopped(tmp_path):
    spec = load_spec(TOY / "unaffected.json")
    # Stands in for a leftover thread that outlives the tests.
    spec.test_command = ["python", "-c", "import pytest, threading, time; "
                         "threading.Thread(target=time.sleep, args=(600,)).start(); "
                         "pytest.main(['--junitxml=/out/junit.xml'])"]
    out, result = compare(spec, tmp_path, ca_bundle=CA)
    for side in ("old", "new"):
        run = result["sides"][side]["runs"][0]
        assert run["status"] == "completed" and run["lingered"] and run["exit_code"] is None
        assert run["seconds"] < 120
        assert outcomes(out, side) == {"test_welcome": "passed"}


def test_script_shows_what_differs(tmp_path):
    out, result, outputs = compare_script(load_spec(TOY / "breaks.json"), TOY / "try_it.py", tmp_path, repeats=2, ca_bundle=CA)
    assert outputs["old"] == ["['greet', 'shout']\nHello, Ada!\nexit code 0\n"] * 2
    assert outputs["new"] == ["['greet']\nHello, Ada!\nexit code 0\n"] * 2
    assert explain_script(result, outputs).startswith("DIFFERENT")
    assert "shout" in (out / "old" / "script" / "1" / "output.log").read_text()


def test_isolation_holds_and_nothing_is_left_behind():
    failed = [(name, detail) for name, ok, detail in doctor.run(ca_bundle=CA) if not ok]
    assert failed == []
    assert docker("ps", "-aq", "--filter", "name=br-.*-(hang|hog|bomb|probe)") == ""
