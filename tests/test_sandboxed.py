"""End to end, in real sandboxes. Skipped where Docker or gVisor is missing."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from blast_radius import choose, dependents, doctor
from blast_radius.behavior import explain_script
from blast_radius.cli import main
from blast_radius.labels import label_directory
from blast_radius.runner import compare, compare_script
from blast_radius.sandbox import SandboxError, Session, build_image, clean, docker, require_gvisor
from blast_radius.spec import Limits, load_spec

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


def test_limits_can_be_ignored_to_see_what_would_break(tmp_path):
    spec = load_spec(TOY / "capped.json")
    spec.ignore_limits = True
    out, result = compare(spec, tmp_path, ca_bundle=CA)
    assert [result["sides"][side]["prepare"]["library_version"] for side in ("old", "new")] == ["1.0", "2.0"]
    verdict = label_directory(out)
    assert verdict["label"] == "unaffected" and verdict["limits_ignored"]


def test_choosing_projects_for_a_real_release(tmp_path, monkeypatch):
    def fixed(library, name):
        release = dependents.fetch_json(f"https://pypi.org/pypi/{name}/1.8.1/json")
        return {"name": name, "version": "1.8.1", "links": {}, "files": release["urls"],
                "extras": [],
                "requirements": dependents.requirements_on(library, release["info"]["requires_dist"])}
    monkeypatch.setattr(dependents, "look", fixed)
    monkeypatch.setattr(dependents, "find", lambda *args: ([], 0, 0))
    plan = choose.make_plan("qrcode", "8.2", "9.0rc3", None, 0, ["django-otp"], 5, tmp_path, CA, lambda message: None)
    (project,) = plan["projects"]
    assert project["chosen"] and project["allows_new"]
    assert {"qrcode.main.make", "qrcode.image.svg.SvgImage"} <= {use["what"] for use in project["uses"]}
    assert load_spec(tmp_path / "django-otp.json").extras == ["qrcode"]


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
    script = tmp_path / "try_it.py"
    script.write_text((TOY / "try_it.py").read_text()
                      + "\nimport sys\nprint('careful', file=sys.stderr)\nfor name in ('a.txt', 'conftest.py'): open('/out/files/' + name, 'w').write('kept')\n")
    out, result, ran = compare_script(load_spec(TOY / "breaks.json"), script, tmp_path, repeats=2, ca_bundle=CA)
    assert [run.stdout for run in ran["old"]] == [b"['greet', 'shout']\nHello, Ada!\n"] * 2
    assert [run.stdout for run in ran["new"]] == [b"['greet']\nHello, Ada!\n"] * 2
    assert {run.stderr for run in ran["old"] + ran["new"]} == {b"careful\n"}
    answer = explain_script(result, ran)
    assert answer.startswith("DIFFERENT") and "standard error" not in answer
    assert "shout" in (out / "old" / "script" / "1" / "stdout.log").read_text()
    # A file such as conftest.py would run if someone used pytest in the results' folder.
    saved = out / "new" / "script" / "2" / "files"
    assert sorted(path.name for path in saved.iterdir()) == ["001.txt", "002.data"]
    assert result["sides"]["new"]["script"][1]["files"] == {"001.txt": "a.txt", "002.data": "conftest.py"}


def leftovers(pid):
    label = f"label=blast-radius.pid={pid}"
    return [docker(*what, "--filter", label) for what in (("ps", "-aq"), ("volume", "ls", "-q"), ("network", "ls", "-q"))]


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL])
def test_nothing_is_left_running_when_the_helper_is_stopped(tmp_path, how):
    script = tmp_path / "wait.py"
    script.write_text("import time; time.sleep(600)")
    helper = subprocess.Popen([sys.executable, "-m", "blast_radius", "script", str(TOY / "breaks.json"),
                               str(script), "--out", str(tmp_path / "out")], stderr=subprocess.PIPE, text=True)
    for line in helper.stderr:
        if "running the script" in line:
            break
    while not docker("ps", "-q", "--filter", f"label=blast-radius.pid={helper.pid}"):
        time.sleep(0.2)
    clean()
    assert all(leftovers(helper.pid)[:2])  # it is still in use
    helper.send_signal(how)
    helper.stderr.read()
    helper.wait(60)
    if how == signal.SIGKILL:
        clean()
    assert leftovers(helper.pid) == ["", "", ""]


def test_batch_runs_projects_side_by_side_and_labels_each(tmp_path, capfd):
    specs = [str(TOY / f"{name}.json") for name in ("breaks", "capped", "unaffected")]
    assert main(["batch", *specs, "--workers", "3", "--confirm", "2", "--out", str(tmp_path)]) == 0
    (path,) = tmp_path.glob("batch-*.json")
    checks = json.loads(path.read_text())["checks"]
    assert [each["label"] for each in checks] == ["broke", "could_not_test", "unaffected"]
    assert [label_directory(each["results"])["label"] for each in checks] == [each["label"] for each in checks]


def test_stopped_batch_leaves_nothing_running(tmp_path):
    before = docker("ps", "-aq")
    helper = subprocess.Popen([sys.executable, "-m", "blast_radius", "batch", str(TOY / "breaks.json"),
                               str(TOY / "unaffected.json"), "--workers", "2", "--out", str(tmp_path)])
    while docker("ps", "-aq") == before:
        time.sleep(0.2)
    helper.send_signal(signal.SIGTERM)
    assert helper.wait(90) == 128 + signal.SIGTERM
    assert docker("ps", "-aq") == before


def test_container_stops_itself_if_nobody_does(monkeypatch, tmp_path):
    monkeypatch.setattr("blast_radius.sandbox.GRACE_SECONDS", -590)
    with Session(build_image("3.12"), Limits(), tmp_path) as session:
        done = session.run("forgotten", ["sleep", "600"], seconds=600)
    assert done.seconds < 60 and done.exit_code == 124


def test_isolation_holds_and_nothing_is_left_behind():
    failed = [(name, detail) for name, ok, detail in doctor.run(ca_bundle=CA) if not ok]
    assert failed == []
    assert docker("ps", "-aq", "--filter", "name=br-.*-(hang|hog|bomb|probe)") == ""
