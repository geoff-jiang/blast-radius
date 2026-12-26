import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

import blast_radius
from blast_radius.cli import explain_script
from blast_radius.labels import ADDRESS
from blast_radius.results import (count_outcomes, environment_changes, parse_freeze, parse_junit,
                                  read_output_files)
from blast_radius.runner import test_argv as argv_for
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
])
def test_spec_rejects(change):
    with pytest.raises(SpecError):
        parse_spec(spec(**change))


def test_spec_rejects_cutoff_without_time_zone():
    with pytest.raises(SpecError):
        parse_spec({**spec(), "exclude_newer": "2024-01-01"})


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
    b"", b"<testsuites>", b'<!DOCTYPE x [<!ENTITY a "b">]><testsuites/>'])
def test_junit_rejects_unusable_reports(data):
    assert parse_junit(data) is None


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
    assert read_output_files(stream, {"lock.txt", "junit.xml"}) == {"lock.txt": b"ok"}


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
        return {ADDRESS.sub("0x", t["id"]) for t in parse_junit(report.read_bytes())}

    everything = ids()
    assert len(everything) == 9
    chosen = {name for name in everything if "other" not in name}
    wanted.write_text(json.dumps(sorted(chosen)))
    assert ids("-p", "blast_radius_recheck") == chosen
    wanted.write_text(json.dumps(["::tests.test_broken"]))
    assert ids("-p", "blast_radius_recheck") == {"::tests.test_broken"}


def script_result(old=0, new=0, status="completed", changes=("lib",)):
    return {
        "spec": {"library": "lib"},
        "environment_changes": {name: {} for name in changes},
        "sides": {side: {"prepare": {"status": "ok"}, "script": [{"status": status, "exit_code": code}]}
                  for side, code in (("old", old), ("new", new))},
    }


@pytest.mark.parametrize("result, old, new, answer", [
    (script_result(), ["a"], ["a"], "SAME"),
    (script_result(), ["a"], ["b"], "DIFFERENT"),
    (script_result(new=1), ["a"], ["error"], "DIFFERENT"),
    (script_result(), ["a", "b"], ["a", "a"], "UNSTEADY"),
    (script_result(old=1, new=1), ["error"], ["error"], "COULDN'T COMPARE"),
    (script_result(status="timeout"), ["a"], ["a"], "COULDN'T COMPARE"),
    (script_result(), ["a"], [], "COULDN'T RUN"),
])
def test_script_answers(result, old, new, answer):
    assert explain_script(result, {"old": old, "new": new}).startswith(answer + ":")


def test_script_answer_shows_the_difference_safely():
    text = explain_script(script_result(changes=("lib", "other")), {"old": ["same\nhelp"], "new": ["same\n\x1b[2J"]})
    assert "-help" in text and "+?[2J" in text and "\x1b" not in text
    assert "Other packages changed too: other" in text
