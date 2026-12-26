import json

import pytest

from blast_radius.cli import main
from blast_radius.failures import analyse, find_cause, title
from blast_radius.report import ReportError, add_explanations, build, code, find_results, render

SITE = "/venv/lib/python3.12/site-packages"
KEYWORD = "TypeError: Client.__init__() got an unexpected keyword argument 'proxies'"


def where(message, *frames, library="lib", dependent="dep"):
    traceback = "\n".join(f"{path}:{n}: in f\n    call()" for n, path in enumerate(frames, 1))
    return analyse(message, traceback, library, dependent)[1]


# Causes

@pytest.mark.parametrize("message, expected", [
    (KEYWORD, "`proxies=` is no longer accepted by `Client`"),
    (f'failed on setup with "{KEYWORD}"', "`proxies=` is no longer accepted by `Client`"),
    ("ImportError: cannot import name 'url_decode' from 'lib.urls' (/venv/lib/urls.py)",
     "`lib.urls` no longer has `url_decode`"),
    ("AttributeError: module 'lib' has no attribute 'old'", "`lib` no longer has `old`"),
    ("ModuleNotFoundError: No module named 'lib.old'", "The module `lib.old` is gone"),
    ("AttributeError: property 'args' of 'Context' object has no setter", "`Context.args` can no longer be set"),
    ("AttributeError: 'Client' object has no attribute 'old'", "`Client` no longer has `old`"),
    ("TypeError: P.metavar() missing 1 required positional argument: 'ctx'",
     "Calls to `P.metavar` no longer match its arguments"),
    ("""AssertionError: assert 1 == 0 + where 1 = <Result TypeError('P.metavar() takes 1 positional argument but 2 were given')>.exit_code""",
     "Calls to `P.metavar` no longer match its arguments"),
    ("""assert '{"a":1}' == '{"a": 1}'\n\n  - {"a": 1}""", "Output differs only in spacing"),
])
def test_recognizes_a_cause(message, expected):
    cause = find_cause(message)
    assert title(cause.key, cause.names) == expected


@pytest.mark.parametrize("message", [
    None, "", "assert False", "AssertionError: assert 'a' == 'b'",
    "AttributeError: 'NoneType' object has no attribute 'x'",      # a symptom, not an API change
    f"AssertionError: assert 'ok' in \"{KEYWORD}\"",                # only quotes an error
    "assert 'a b' == 'a b'",
])
def test_does_not_invent_a_cause(message):
    assert find_cause(message) is None


# Locations

def test_failure_in_the_projects_own_code():
    found = where(KEYWORD, "tests/conftest.py", "src/dep/client.py")
    assert (found.where, found.frame.path) == ("project", "src/dep/client.py")


def test_library_frames_below_do_not_hide_the_caller():
    assert where("KeyError: 'x'", "tests/test_a.py", "dep/a.py", f"{SITE}/lib/core.py",
                 "/usr/local/lib/python3.12/json/decoder.py").where == "project"


def test_a_project_installed_into_site_packages_is_still_itself():
    assert where(KEYWORD, "tests/test_a.py", f"{SITE}/my_dep/a.py", dependent="My-Dep").where == "project"


@pytest.mark.parametrize("path", ["tests/test_a.py", "src/dep/test/test_a.py", "a_test.py", "conftest.py"])
def test_wrong_use_of_the_library_in_a_test(path):
    assert where(KEYWORD, path).where == "tests"


def test_a_failed_check_in_a_test_is_unclear():
    assert where("AssertionError: assert 1 == 2", "tests/test_a.py").where == "unclear"


def test_an_error_reported_inside_a_result_is_unclear():
    message = """assert 1 == 0 + where 1 = <Result TypeError("f() got an unexpected keyword argument 'x'")>.exit_code"""
    assert where(message, "tests/test_a.py").where == "unclear"


def test_no_traceback_is_unclear():
    assert where(KEYWORD).why == "no traceback was saved"


def test_failure_through_another_package():
    called_back = where("mock.AllMocked: no", "tests/test_a.py", "dep/a.py", f"{SITE}/lib/client.py", f"{SITE}/mock/router.py")
    on_import = where("ImportError: cannot import name 'x' from 'lib.urls'", "tests/test_a.py", f"{SITE}/flask_login/utils.py")
    assert (called_back.where, called_back.package, called_back.frame.path) == ("package", "mock", "dep/a.py")
    assert (on_import.where, on_import.package) == ("package", "flask-login")


def test_an_assertion_helper_is_not_blamed():
    message = "twisted.trial.unittest.FailTest: '' != 'a'"
    cause, found = analyse(message, f"tests/test_a.py:3: \n{SITE}/twisted/trial/_synctest.py:4: in assertEqual",
                           "lib", "dep")
    assert cause is None and found.where == "unclear"


def test_only_the_last_exception_in_a_chain_counts():
    text = "dep/a.py:1: KeyError\n\nDuring handling of the above exception, another exception occurred:\ntests/test_a.py:2: TypeError"
    assert analyse(KEYWORD, text, "lib", "dep")[1].where == "tests"


# The report

def save(root, name, broken=(), passing=5, label="broke", started="2026-01-01", **changes):
    """Save one finished run. `broken` holds (test, message, traceback)."""
    directory = root / name
    run = directory / "new" / "runs" / "1"
    run.mkdir(parents=True)
    from xml.sax.saxutils import escape, quoteattr
    cases = "".join(f'<testcase classname={quoteattr(t.rpartition("::")[0])} name={quoteattr(t.rpartition("::")[2])}>'
                    f'<failure message={quoteattr(m)}>{escape(tb)}</failure></testcase>' for t, m, tb in broken)
    (run / "junit.xml").write_text(f"<testsuites>{cases}</testsuites>")
    spec = {"library": "lib", "old": "1.0", "new": "2.0", "dependent": name, "python": "3.12",
            "source": {"github": f"o/{name}", "commit": "abc"}, "extra_requirements": ["pytest", "mock>=1"]}
    spec.update(changes.pop("spec", {}))
    (directory / "result.json").write_text(json.dumps({"started": started, "spec": spec, "sides": {
        "old": {"prepare": {}}, "new": {"prepare": {}}}}))
    verdict = {"label": label, "reason": "r", "summary": f"summary of {name}.", "runs": {"old": 5, "new": 5},
               "confirmed": True, "other_packages_changed": [],
               "counts": {"broke": len(broken), "passing": passing, "not_compared": 0},
               "tests": {"broke": [{"id": t, "message": m, "old": {"passed": 5}, "new": {"failed": 5}} for t, m, _ in broken]}}
    verdict.update(changes)
    (directory / "verdict.json").write_text(json.dumps(verdict))


@pytest.fixture
def release(tmp_path):
    save(tmp_path, "app", [("t::a", KEYWORD, "tests/t.py:1: \napp/c.py:7: TypeError"),
                           ("t::b", "assert 1 == 2", "tests/t.py:4: AssertionError")])
    save(tmp_path, "tool", [("t::a", KEYWORD, "tests/test_t.py:9: TypeError")])
    save(tmp_path, "quiet", label="unaffected")
    save(tmp_path, "capped", label="could_not_test",
         detail="Because capped==1.0 depends on lib>=1,<2 and you require lib==2.0, we can conclude")
    return tmp_path


def project(report, name):
    return next(p for p in report["projects"] if p["name"] == name)


def test_groups_projects_by_cause_and_separates_test_only_breaks(release):
    report = build(find_results([release]))
    shared = report["causes"][0]
    assert shared["id"] == "argument-proxies"
    assert {p["name"] for p in shared["projects"]} == {"app", "tool"}
    assert (project(report, "app")["broke_in"], project(report, "tool")["broke_in"]) == ("project", "tests")
    text = render(report)
    assert "**2 of 4 projects broke**" in text
    assert "fails in its own code: app" in text and "fails only in its tests: tool" in text
    assert "https://github.com/o/app/blob/abc/app/c.py#L7" in text
    assert "`capped requires lib>=1,<2`" in text


def test_points_at_the_package_a_break_came_through(tmp_path):
    message = "mock.AllMocked: no"
    save(tmp_path, "mock", [("t::a", message, "tests/t.py:1: \nmock/router.py:7: AllMocked")])
    save(tmp_path, "user", [("t::a", message, f"tests/t.py:1: \n{SITE}/lib/c.py:3: in f\n{SITE}/mock/router.py:7: AllMocked")])
    report = build(find_results([tmp_path]))
    assert len(report["causes"]) == 1
    text = render(report)
    assert ("**user** fails through mock, which broke too, so fixing that may be enough. "
            "It lists mock as a test requirement") in text


def test_does_not_promise_a_fix_when_a_project_also_fails_by_itself(tmp_path):
    message = "ImportError: cannot import name 'x' from 'lib.urls'"
    save(tmp_path, "mock", [("::t", message, "mock/a.py:7: in <module>")])
    save(tmp_path, "user", [("::a", message, f"tests/a.py:1: in <module>\n{SITE}/mock/a.py:7: in <module>"),
                            ("::b", message, "tests/b.py:1: in <module>")])
    text = render(build(find_results([tmp_path])))
    assert "**user** fails through mock, which broke too. It lists" in text


def test_test_only_is_not_claimed_when_nothing_ran(tmp_path):
    save(tmp_path, "app", [("::t", KEYWORD, "tests/t.py:1: TypeError")], passing=0)
    assert project(build(find_results([tmp_path])), "app")["broke_in"] == "unclear"


def test_a_suite_that_stopped_working_shows_its_last_error(tmp_path):
    save(tmp_path, "app", passing=0, counts={}, tests={})
    (tmp_path / "app/new/runs/1/output.log").write_text("Traceback:\nImportError: gone\nexit\n")
    text = render(build(find_results([tmp_path])))
    assert "`ImportError: gone`" in text and "Whole suite" in text


def test_counts_repeats_of_a_test_apart_from_the_whole_suite(tmp_path):
    def broke(name, times, **more):
        return {"id": name, "message": KEYWORD, "old": {"passed": times}, "new": {"failed": times}, **more}
    save(tmp_path, "app", runs={"old": 1, "new": 1}, rechecks=4, tests={"broke": [broke("t::a", 5)]})
    text = render(build(find_results([tmp_path])))
    assert "Each failure was seen at least 5 times." in text and "whole suite, not when" not in text
    save(tmp_path, "tool", runs={"old": 3, "new": 3}, rechecks=4,
         tests={"broke": [broke("t::a", 3, only_in_full_suite=True)]})
    text = render(build(find_results([tmp_path])))
    assert "at least 3 times." in text
    assert "**tool**: 1 test failed only as part of the whole suite" in text


def test_no_break(tmp_path):
    save(tmp_path, "quiet", label="unaffected")
    text = render(build(find_results([tmp_path])))
    assert "**No project broke**" in text and "## What broke them" not in text


def test_a_rerun_replaces_the_older_result(tmp_path):
    save(tmp_path / "1", "app", label="unaffected", started="2026-01-02")
    save(tmp_path / "2", "app", [("t::a", KEYWORD, "")], started="2026-01-01")
    assert [v["label"] for _, _, v in find_results([tmp_path])] == ["unaffected"]


def test_refuses_two_releases(tmp_path):
    save(tmp_path, "a", label="unaffected")
    save(tmp_path, "b", label="unaffected", spec={"new": "3.0"})
    with pytest.raises(ReportError, match="several"):
        find_results([tmp_path])


@pytest.mark.parametrize("text", ["@someone", "[x](http://evil)", "`` ` ``", "<script>", "a\nb", "\x1b[31m\u202e"])
def test_strangers_text_stays_inside_code(text):
    shown = code(text)
    fence = shown[:len(shown) - len(shown.lstrip("`"))]
    inside = shown[len(fence):-len(fence)]
    assert fence and shown.endswith(fence) and fence not in inside
    assert "\n" not in shown and all(c.isprintable() for c in shown)


# Explanations

def told(**changes):
    return {"release": "lib 2.0", "written_by": "Claude", "ai": True,
            "explanations": {"argument-proxies": "It was removed."}} | changes


def test_explanations_are_marked_as_ai_written(release):
    report = build(find_results([release]))
    assert "Explanation" not in render(report)
    add_explanations(report, told())
    text = render(report)
    assert "> **Explanation.** It was removed." in text
    assert "Written by Claude, an AI, not by the test run" in text


@pytest.mark.parametrize("data, problem", [
    (told(release="lib 3.0"), "are for lib 3.0"),
    (told(explanations={"nope": "x"}), "no such cause"),
    (told(ai=None), "who wrote them"),
    ([], "must look like"),
])
def test_rejects_explanations_that_do_not_fit(release, data, problem):
    with pytest.raises(ReportError, match=problem):
        add_explanations(build(find_results([release])), data)


def test_command_writes_both_files(release, tmp_path, capsys):
    out = tmp_path / "out"
    assert main(["report", str(release), "--out", str(out)]) == 0
    assert json.loads((out / "report.json").read_text())["report_version"] == 1
    assert (out / "report.md").read_text().startswith("# lib 2.0: effect on 4 projects")
    assert main(["report", str(tmp_path / "missing")]) == 2
