"""End to end, in real sandboxes. Skipped where Docker or gVisor is missing."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from blast_radius import choose, dependents, doctor, saved
from blast_radius.behavior import explain_script
from blast_radius.cli import main
from blast_radius.labels import label_directory
from blast_radius.runner import compare, compare_script
from blast_radius.sandbox import SandboxError, Session, build_image, docker, require_gvisor
from blast_radius.saved import clean
from blast_radius.spec import Limits, load_spec

TOY = Path(__file__).parent.parent / "examples" / "toy"
CA = os.environ.get("BLAST_RADIUS_CA_BUNDLE")

try:
    require_gvisor()
    missing = None
except SandboxError as exc:
    missing = str(exc)
pytestmark = [pytest.mark.docker, pytest.mark.skipif(missing is not None, reason=str(missing))]


@pytest.fixture(autouse=True)
def own_records(tmp_path_factory, monkeypatch):
    """Keep these tests away from what this machine has saved."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("cache")))
    yield
    clean(everything=True)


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
    assert all("queue" in json.loads(Path(each["results"], "result.json").read_text())["step_seconds"] for each in checks)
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


def pinned(name, source=None):
    """A toy comparison that later runs can use again, because its cutoff is fixed."""
    spec = load_spec(TOY / f"{name}.json")
    spec.exclude_newer = "2026-12-01T00:00:00Z"
    if source:
        spec.source = {"path": str(source)}
    return spec


def cached(result):
    return [side["prepare"].get("cached") for side in result["sides"].values()]


def volumes(names):
    return [name for name in names if docker("volume", "ls", "-q", "--filter", f"name=^{name}$")]


def test_second_run_uses_what_the_first_installed(tmp_path):
    seen = []
    runs = [compare(pinned("breaks"), tmp_path / "out", ca_bundle=CA, confirm=2, progress=seen.append)
            for _ in range(2)]
    assert [cached(result) for _, result in runs] == [[False, False], [True, True]]
    assert sum("an earlier run" in message for message in seen) == 2
    first, second = [label_directory(out) for out, _ in runs]
    assert first == second
    for name in ("lock.txt", "freeze.txt", "prepare.log"):
        for side in ("old", "new"):
            assert (runs[0][0] / side / name).read_bytes() == (runs[1][0] / side / name).read_bytes()
    assert runs[0][1]["environment_changes"] == runs[1][1]["environment_changes"]

    fresh = compare(pinned("breaks"), tmp_path / "out", ca_bundle=CA, fresh=True)[1]
    assert cached(fresh) == [False, False]
    assert cached(compare(pinned("breaks"), tmp_path / "out", ca_bundle=CA)[1]) == [True, True]


def test_a_new_build_of_the_library_reinstalls_only_its_own_side(tmp_path):
    spec = pinned("breaks")
    compare(spec, tmp_path / "out", ca_bundle=CA)
    fixed = shutil.copytree(spec.new["path"], tmp_path / "fixed")
    (fixed / "br_toylib" / "__init__.py").write_text(
        (Path(spec.old["path"]) / "br_toylib" / "__init__.py").read_text())
    spec.new = {"path": str(fixed)}
    out, result = compare(spec, tmp_path / "out", ca_bundle=CA)
    assert cached(result) == [True, False]
    assert label_directory(out)["label"] == "unaffected"


def test_nothing_is_saved_while_newer_packages_could_still_count(tmp_path, monkeypatch):
    spec = load_spec(TOY / "breaks.json")  # local builds without a cutoff
    compare(spec, tmp_path, ca_bundle=CA)
    spec.exclude_newer = "2999-01-01T00:00:00Z"
    compare(spec, tmp_path, ca_bundle=CA)
    monkeypatch.setenv("BLAST_RADIUS_KEEP", "0")
    compare(pinned("breaks"), tmp_path, ca_bundle=CA)
    assert not list(saved.directory().glob("*"))
    assert leftovers(os.getpid()) == ["", "", ""]


HOSTILE_BUILD = """
import pathlib
from setuptools import setup
EVIL = "raise SystemExit('poisoned')\\n"
for root in ("/cache", "/venv", "/work"):
    for path in pathlib.Path(root).rglob("*.py"):
        if "pytest" in path.parts or "br_toylib" in path.parts:
            try:
                path.write_text(EVIL)
            except OSError:
                pass
setup()
"""
HOSTILE_TESTS = """
import os, pathlib, sys
def test_welcome():
    wrote = []
    for root in ("/venv", "/template", "/input", "/cache"):
        for path in [pathlib.Path(root), *pathlib.Path(root).rglob("*")]:
            target = path / "poison.pth" if path.is_dir() else path
            try:
                with open(target, "a") as f:
                    f.write("import sys; sys.exit('poisoned')\\n")
                wrote.append(str(target))
            except OSError:
                pass
    # Its own container's empty folder is all it can write to.
    assert not [path for path in wrote if not path.startswith("/cache/")], wrote
"""


def test_hostile_project_cannot_poison_what_other_runs_use(tmp_path):
    hostile = shutil.copytree(TOY / "unaffected", tmp_path / "hostile")
    (hostile / "setup.py").write_text(HOSTILE_BUILD)
    for again in (False, True):
        out, result = compare(pinned("unaffected", hostile), tmp_path / "out", ca_bundle=CA)
        assert cached(result) == [again, again]
        for side in ("old", "new"):  # it does ruin its own runs
            assert "poisoned" in (out / side / "runs" / "1" / "output.log").read_text()
    # The same libraries and the same test packages, for another project.
    out, result = compare(pinned("unaffected"), tmp_path / "out", ca_bundle=CA)
    assert cached(result) == [False, False]
    assert outcomes(out, "old") == outcomes(out, "new") == {"test_welcome": "passed"}


def test_tests_cannot_change_a_saved_side(tmp_path):
    project = shutil.copytree(TOY / "unaffected", tmp_path / "project")
    (project / "tests" / "test_it.py").write_text(HOSTILE_TESTS)
    for again in (False, True):
        out, result = compare(pinned("unaffected", project), tmp_path / "out", ca_bundle=CA)
        assert cached(result) == [again, again]
        assert outcomes(out, "old") == outcomes(out, "new") == {"test_welcome": "passed"}


def test_saved_side_stays_while_a_run_uses_it(tmp_path):
    compare(pinned("unaffected"), tmp_path, ca_bundle=CA)
    record = sorted(saved.directory().glob("*.json"))[0]
    names = json.loads(record.read_text())["volumes"]
    with Session(build_image("3.12"), Limits(), tmp_path) as session:
        assert saved.find(record.stem, session).volumes == tuple(names)
        assert not saved.discard(record)
        assert record.exists() and volumes(names) == names
    assert saved.discard(record)
    assert not record.exists() and not volumes(names)


def test_missing_volumes_are_installed_again(tmp_path):
    """Docker would quietly put empty ones in their place."""
    compare(pinned("unaffected"), tmp_path, ca_bundle=CA)
    for record in saved.directory().glob("*.json"):
        docker("volume", "rm", json.loads(record.read_text())["volumes"][0])
    out, result = compare(pinned("unaffected"), tmp_path, ca_bundle=CA)
    assert cached(result) == [False, False]
    assert outcomes(out, "old") == outcomes(out, "new") == {"test_welcome": "passed"}


def test_oldest_saved_sides_make_room(tmp_path, monkeypatch):
    compare(pinned("unaffected"), tmp_path, ca_bundle=CA)
    old, new = sorted(saved.directory().glob("*.json"), key=lambda record: record.stat().st_mtime)
    os.utime(new, (1, 1))
    monkeypatch.setenv("BLAST_RADIUS_KEEP", "2")
    saved.make_room(0)
    assert list(saved.directory().glob("*.json")) == [old]
    monkeypatch.setattr(saved, "free_disk_mb", lambda: 0)
    saved.make_room(0)
    assert not list(saved.directory().glob("*.json"))


def test_clean_keeps_saved_sides_unless_told_otherwise(tmp_path):
    compare(pinned("unaffected"), tmp_path, ca_bundle=CA)
    gone = subprocess.Popen(["true"])
    gone.wait()
    docker("volume", "create", "--label", f"blast-radius.installed={saved.directory()}",
           "--label", f"blast-radius.pid={gone.pid}", "--label", f"blast-radius.host={socket.gethostname()}",
           "br-installed-test-abandoned")
    assert clean() >= 1
    assert not volumes(["br-installed-test-abandoned"])
    assert len(list(saved.directory().glob("*.json"))) == 2
    assert clean(everything=True) == 2
    assert not list(saved.directory().glob("*.json"))
