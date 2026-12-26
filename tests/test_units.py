import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

import blast_radius
from blast_radius import dependents
from blast_radius.behavior import ScriptRun, explain_script
from blast_radius.cli import STOP_SIGNALS, main, same_version
from blast_radius.labels import ADDRESS
from blast_radius.results import (count_outcomes, environment_changes, parse_freeze, parse_junit,
                                  read_output_files)
from blast_radius.runner import read_prepared, test_argv as argv_for
from blast_radius.sandbox import clean
from blast_radius.sources import pack_directory
from blast_radius.spec import SpecError, parse_spec


def spec(**dependent):
    return {
        "library": {"name": "lib", "old": "1.0", "new": "2.0"},
        "dependent": {"name": "dep", "source": {"pypi": "dep", "version": "3.1"}, **dependent},
    }


def test_spec_defaults():
    parsed = parse_spec(spec())
    assert parsed.test_command == ["python", "-m", "pytest"]
    assert parsed.install == "editable"


@pytest.mark.parametrize("change", [
    {"extra": 1},
    {"source": {"github": "a/b", "commit": "main"}},
    {"source": {"path": "does-not-exist"}},
    {"extras": "test"},
    {"extra_requirements": ["pytest\n--index-url http://evil"]},
    {"env": {"A": 1}},
    {"install": "wheel"},
    {"source": {"path": 1}},
])
def test_spec_rejects(change):
    with pytest.raises(SpecError):
        parse_spec(spec(**change))


def test_spec_rejects_cutoff_without_time_zone():
    with pytest.raises(SpecError):
        parse_spec({**spec(), "exclude_newer": "2024-01-01"})


def test_spec_rejects_endless_limit():
    with pytest.raises(SpecError):
        parse_spec({**spec(), "limits": {"test_seconds": float("inf")}})


def test_junit_outcomes():
    tests = parse_junit(b"""<testsuites><testsuite>
        <testcase classname="a" name="ok" time="0.5"/>
        <testcase classname="a" name="bad"><failure message="boom"/><error message="teardown"/></testcase>
        <testcase classname="a" name="skip"><skipped/></testcase>
        <testcase classname="" name="b"><error message="import"/></testcase>
    </testsuite></testsuites>""")
    assert count_outcomes(tests) == {"passed": 1, "failed": 1, "error": 1, "skipped": 1}
    assert tests[1]["message"] == "boom"


@pytest.mark.parametrize("data", [
    b"", b"<testsuites>", b'<!DOCTYPE x [<!ENTITY a "b">]><testsuites/>',
    '<!DOCTYPE x [<!ENTITY a "b">]><testsuites/>'.encode("utf-16"), b"<testsuites>\xff</testsuites>"])
def test_junit_rejects_unusable_reports(data):
    assert parse_junit(data) is None


def test_junit_refuses_a_report_that_would_fill_memory():
    assert parse_junit(b"<t>" + b"<testcase/>" * 600_000 + b"</t>") is None


def test_junit_ignores_a_made_up_encoding():
    data = b'<?xml version="1.0" encoding="no-such"?><testsuites><testcase name="a" time="nan"/></testsuites>'
    assert parse_junit(data) == [{"id": "::a", "outcome": "passed", "seconds": 0.0, "message": None}]


def test_output_folder_takes_only_plain_names():
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name in ("out/files/a.svg", "out/files/../b", "out/files/c/d e", "out/files/\x1b[2J", "out/stdout"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    stream.seek(0)
    assert read_output_files(stream, {"stdout"}, "files") == (
        {"files/a.svg": b"x", "files/c/d e": b"x", "stdout": b"x"}, ["../b", "\x1b[2J"])


def test_output_files_ignore_links_and_strangers():
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, data in (("out/lock.txt", b"ok"), ("out/other", b"no")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("out/junit.xml")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    stream.seek(0)
    assert read_output_files(stream, {"lock.txt", "junit.xml"}) == ({"lock.txt": b"ok"}, [])


def test_environment_changes():
    old = parse_freeze("a==1\nb==2\n-e file:///work/src\n")
    new = parse_freeze("a==1\nb==3\nc @ file:///x\n-e file:///work/src\n")
    assert environment_changes(old, new) == {
        "b": {"old": "2", "new": "3"}, "c": {"old": None, "new": "file:///x"}}


def test_pytest_is_asked_for_a_report():
    assert argv_for(["python", "-m", "pytest", "-x"]) == [
        "python", "-m", "pytest", "--junitxml=/out/junit.xml", "--continue-on-collection-errors", "-x"]
    assert argv_for(["python", "run.py"]) == ["python", "run.py"]


def test_packing_is_repeatable(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("1")
    pack_directory(tmp_path / "src", tmp_path / "1", "dep")
    pack_directory(tmp_path / "src", tmp_path / "2", "dep")
    assert (tmp_path / "1").read_bytes() == (tmp_path / "2").read_bytes()


@pytest.mark.parametrize("path, host", [
    ("/simple/pip/", "pypi.org"),
    ("/packages/ab/cd/pip-1.0-py3-none-any.whl.metadata", "files.pythonhosted.org"),
    ("/simple/", None),
    ("/simple/pip/?q=secret", None),
    ("/packages/../simple/pip/", None),
    ("/packages/%2E%2e/x", None),
    ("/packages/https://github.com/", None),
    ("//github.com/simple/pip/", None),
])
def test_mirror_routes(monkeypatch, path, host):
    monkeypatch.setattr(sys, "argv", ["package_mirror.py"])
    where = Path(blast_radius.__file__).parent / "container" / "package_mirror.py"
    module_spec = importlib.util.spec_from_file_location("package_mirror", where)
    mirror = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(mirror)
    assert mirror.upstream_for(path) == host


def test_recheck_plugin_matches_tests_by_report_name(tmp_path):
    """Run it under a real pytest: names from one report must select the same tests in the next."""
    plugin = (Path(blast_radius.__file__).parent / "container" / "blast_radius_recheck.py").read_text()
    wanted = tmp_path / "recheck.json"
    (tmp_path / "plugin").mkdir()
    (tmp_path / "plugin" / "blast_radius_recheck.py").write_text(
        plugin.replace("/input/recheck.json", str(wanted)))
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "test_a.py").write_text("""
import pytest, unittest
class T:
    pass
class TestC:
    @pytest.mark.parametrize("v", ["a.b/c", "x[1]::y", '<&">', "new\\nline", "\\u00e9"])
    def test_p(self, v): pass
class U(unittest.TestCase):
    def test_u(self): pass
@pytest.mark.parametrize("v", [1], ids=[repr(T())])
def test_address(v): pass
def test_other(): pass
""")
    (project / "tests" / "test_broken.py").write_text("import does_not_exist")

    def ids(*extra):
        report = tmp_path / "junit.xml"
        report.unlink(missing_ok=True)
        subprocess.run([sys.executable, "-m", "pytest", "-q", f"--junitxml={report}",
                        "--continue-on-collection-errors", *extra], cwd=project,
                       env={**os.environ, "PYTHONPATH": str(tmp_path / "plugin")}, capture_output=True)
        return {ADDRESS.sub("at 0x", t["id"]) for t in parse_junit(report.read_bytes())}

    everything = ids()
    assert len(everything) == 9
    chosen = {name for name in everything if "other" not in name}
    wanted.write_text(json.dumps(sorted(chosen)))
    assert ids("-p", "blast_radius_recheck") == chosen
    wanted.write_text(json.dumps(["::tests.test_broken"]))
    assert ids("-p", "blast_radius_recheck") == {"::tests.test_broken"}


def script_result(changes=("lib",)):
    return {
        "spec": {"library": "lib"},
        "environment_changes": {name: {} for name in changes},
        "sides": {side: {"prepare": {"status": "ok"}} for side in ("old", "new")},
    }


def ran(*stdout, status="completed", code=0, **more):
    return [ScriptRun(status, code, out, **more) for out in stdout]


HUNG = ran(b"", b"", status="timeout", code=None)


@pytest.mark.parametrize("old, new, answer", [
    (ran(b"a"), ran(b"a"), "SAME"),
    (ran(b"a"), ran(b"b"), "DIFFERENT"),
    (ran(b"a"), ran(b"a", code=1), "DIFFERENT"),
    (ran(b""), ran(b"", code=1), "DIFFERENT"),
    (ran(b""), ran(b"b"), "DIFFERENT"),
    (ran(b"a", b"b"), ran(b"a", b"a"), "UNSTEADY"),
    (ran(b"a", b"a"), ran(b"a", b"b"), "UNSTEADY"),
    (ran(b"error", code=1), ran(b"error", code=1), "COULDN'T COMPARE"),
    (HUNG, HUNG, "COULDN'T COMPARE"),
    (HUNG, ran(b"a", b"a"), "COULDN'T COMPARE"),
    (ran(b"a", b"a"), HUNG, "DIFFERENT"),
    (ran(b"a", b"a"), [HUNG[0], *ran(b"a")], "UNSTEADY"),
    (ran(b"a"), ran(b"a", status="disk_limit"), "COULDN'T COMPARE"),
    (ran(None), ran(b"a"), "COULDN'T COMPARE"),
    (ran(b"a"), ran(None), "COULDN'T COMPARE"),
    (ran(b"\n"), ran(b"\n"), "COULDN'T COMPARE"),
    (ran(b"a"), [], "COULDN'T RUN"),
    (ran(b"flags 0x01"), ran(b"flags 0x02"), "DIFFERENT"),
    (ran(b"<X at 0x7f01>"), ran(b"<X at 0x7f02>"), "SAME"),
    (ran(b"\xff"), ran(b"\xfe"), "DIFFERENT"),
    (ran(b"a"), ran(b"a", stderr=b"warning"), "SAME"),
    (ran(b"", files={"a.svg": b"1"}), ran(b"", files={"a.svg": b"1"}), "SAME"),
    (ran(b"a", files={"a.svg": b"1"}), ran(b"a", files={"a.svg": b"2"}), "DIFFERENT"),
    (ran(b"a", files={"a.svg": b"1"}), ran(b"a"), "DIFFERENT"),
    (ran(b"a", skipped=["big"]), ran(b"a", skipped=["big"]), "COULDN'T COMPARE"),
    (ran(b"a", skipped=["big"]), ran(b"b", skipped=["big"]), "DIFFERENT"),
    (ran(b"", files={"t": b"1"}) + ran(b"", files={"t": b"2"}), ran(b"", files={"t": b"3"}) + ran(b"", files={"t": b"4"}),
     "COULDN'T COMPARE"),
])
def test_script_answers(old, new, answer):
    assert explain_script(script_result(), {"old": old, "new": new}).startswith(answer + ":")


def test_script_answer_shows_the_difference_safely():
    old, new = ran(b"same\nhelp"), ran(b"same\n\x1b[2J", stderr=b"\x1b[2JDeprecationWarning")
    text = explain_script(script_result(), {"old": old, "new": new})
    assert "- help" in text and "+ ?[2J" in text and "\x1b" not in text
    assert "standard error" in text and "DeprecationWarning" in text


def test_script_answer_shows_where_a_long_line_differs():
    old, new = ran(b"x" * 5000 + b"OLD" + b"y" * 5000), ran(b"x" * 5000 + b"NEW" + b"y" * 5000)
    text = explain_script(script_result(), {"old": old, "new": new})
    assert "OLD" in text and "NEW" in text and len(text) < 1000


def test_script_answer_names_files_that_never_settle():
    old = ran(b"a", files={"a.pdf": b"1"}) + ran(b"a", files={"a.pdf": b"2"})
    text = explain_script(script_result(), {"old": old, "new": old})
    assert text.startswith("SAME") and "change between runs: a.pdf" in text


@pytest.mark.parametrize("report", [
    {"status": "ok\n\x1b[2JBROKE", "stage_seconds": {}},
    {"status": "ok"},
    {"status": "ok", "stage_seconds": {"a": "x"}},
    {"status": "ok", "stage_seconds": {"a": 10 ** 400}},
    {"status": "ok", "stage_seconds": {"a": float("nan")}},
    [],
])
def test_forged_install_report_is_refused(report):
    with pytest.raises((AttributeError, KeyError, TypeError, ValueError, OverflowError)):
        read_prepared(json.dumps(report))


def test_forged_library_version_is_not_shown():
    report = {"status": "ok", "stage_seconds": {}, "library_version": "1.0\nUNAFFECTED: \x1b[2J"}
    assert read_prepared(json.dumps(report))["library_version"] is None
    assert read_prepared(json.dumps({**report, "library_version": "1.0rc1+x"}))["library_version"] == "1.0rc1+x"


def test_same_version_on_both_sides_is_noted():
    def result(old, new):
        return {"spec": {"library": "lib"}, "sides": {
            "old": {"prepare": {"library_version": old}}, "new": {"prepare": {"library_version": new}}}}
    assert "both sides report lib 1.0" in same_version(result("1.0", "1.0"))
    assert same_version(result("1.0", "2.0")) is None and same_version(result(None, None)) is None


def test_dependents_are_matched_by_whole_name():
    lines = ["Lib.x>=1", "lib-x[a]; extra == 'b'", "lib-x-more", "lib", "my-lib-x"]
    assert dependents.requirements_on("lib_x", lines) == lines[:2]
    assert dependents.requirements_on("lib", None) == []


def test_missing_spec_is_reported(tmp_path, capsys):
    assert main(["run", str(tmp_path / "none.json")]) == 2
    assert "could not read" in capsys.readouterr().err
    (tmp_path / "bad.json").write_bytes(b"\xff\xfe")
    assert main(["run", str(tmp_path / "bad.json")]) == 2


def test_clean_removes_only_folders_of_dead_runs(tmp_path, monkeypatch):
    monkeypatch.setattr("blast_radius.sandbox.docker", lambda *args, **kwargs: "")
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    dead = subprocess.Popen(["true"])
    dead.wait()
    keep = ["blast-radius-my-fork", "blast-radius-0.2.0-src", "blast-radius-run-notes-old",
            f"blast-radius-run-{'9' * 30}-abcdefgh", f"blast-radius-run-{os.getpid()}-abcdefgh"]
    for name in [*keep, f"blast-radius-run-{dead.pid}-abcdefgh"]:
        (tmp_path / name).mkdir()
    assert clean() == 1
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(keep)


def test_nohup_is_respected():
    before = {name: signal.getsignal(name) for name in STOP_SIGNALS}
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        assert main(["label", "does-not-exist"]) == 2
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
        assert signal.getsignal(signal.SIGTERM) not in (signal.SIG_IGN, signal.SIG_DFL)
    finally:
        for name, handler in before.items():
            signal.signal(name, handler)


@pytest.mark.parametrize("folder", ["../up", "/abs", "a/../../b", "a b", 3, ""])
def test_folder_must_stay_inside_the_source(folder):
    data = {"library": {"name": "lib", "old": "1", "new": "2"},
            "dependent": {"name": "dep", "source": {"pypi": "dep", "version": "1"}, "folder": "packages/dep"}}
    assert parse_spec(data).folder == "packages/dep"
    data["dependent"]["folder"] = folder
    with pytest.raises(SpecError):
        parse_spec(data)
