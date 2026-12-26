import json

import pytest

from blast_radius.cli import explain
from blast_radius.labels import label, label_directory, needs_rerun, settled_by_rechecks, names_to_recheck
from blast_radius.results import parse_junit

P, F, E, S = "passed", "failed", "error", "skipped"


def run(outcomes=None, status="completed", exit_code=0, seconds=1.0):
    """One run and its tests. `outcomes` maps test id to outcome; None means no report."""
    tests = None if outcomes is None else [
        {"id": name, "outcome": outcome, "seconds": 0, "message": "boom" if outcome in (F, E) else None}
        for name, outcome in outcomes.items()]
    return {"status": status, "exit_code": exit_code, "seconds": seconds,
            "counts": None if tests is None else {}}, tests


def no_report(exit_code=4):
    return run(None, "no_report", exit_code)


def verdict(old, new, prepare_old="ok", prepare_new="ok", changes=("lib",)):
    result = {
        "spec": {"library": "lib", "dependent": "dep", "limits": {"test_seconds": 100}},
        "sides": {"old": {"prepare": {"status": prepare_old}, "runs": [r for r, _ in old]},
                  "new": {"prepare": {"status": prepare_new}, "runs": [r for r, _ in new]}},
        "environment_changes": {name: {} for name in changes},
    }
    return label(result, {"old": [t for _, t in old], "new": [t for _, t in new]})


def by_test(old, new):
    """Label a comparison from one string per test, such as a="PPP/FFF"."""
    letters = {"P": P, "F": F, "E": E, "S": S}
    runs = len(next(iter(old.values())))
    def side(tests):
        return [run({name: letters[s[n]] for name, s in tests.items() if s[n] != "-"}) for n in range(runs)]
    return verdict(side(old), side(new))


@pytest.mark.parametrize("old, new, expected", [
    ("PPP", "PPP", "unaffected"),
    ("PPP", "FFF", "broke"),
    ("PPP", "EFE", "broke"),
    ("PPP", "FPF", "flaky"),
    ("PFP", "FFF", "flaky"),
    ("FPF", "PPP", "flaky"),
    ("FFF", "FFF", "already_failing"),
    ("FFF", "PPP", "unaffected"),
    ("PPP", "SSS", "unaffected"),
    ("PPP", "---", "unaffected"),
    ("SSS", "FFF", "could_not_test"),
    ("---", "FFF", "could_not_test"),
])
def test_one_test_beside_a_passing_one(old, new, expected):
    result = by_test({"m::a": old, "m::ok": "PPP"}, {"m::a": new, "m::ok": "PPP"})
    assert result["label"] == expected


def test_new_failure_shows_despite_old_ones():
    old = {"m::old": "FF", "m::a": "PP", "m::b": "PP", "m::random": "PF"}
    result = by_test(old, {**old, "m::a": "FF"})
    assert result["label"] == "broke"
    assert [t["id"] for t in result["tests"]["broke"]] == ["m::a"]
    assert result["counts"]["already_failing"] == result["counts"]["flaky"] == 1
    assert result["baseline"] == "partial"


def test_file_that_stops_importing_is_a_break():
    # The shape of Flask-Login 0.6.2 on Werkzeug 3.0.0.
    old = {"tests.test_login.T::a": "PP", "tests.test_login.T::b": "FF"}
    result = by_test(old, {"::tests.test_login": "EE"})
    assert result["label"] == "broke"
    assert result["counts"]["not_compared"] == 1
    assert "1 test file could not be loaded" in result["summary"]


def test_file_that_never_imported_is_not_a_break():
    result = by_test({"::tests.test_x": "EE"}, {"::tests.test_x": "EE"})
    assert (result["label"], result["reason"], result["baseline"]) == ("could_not_test", "no_passing_tests", "none")


def test_suite_that_mostly_stopped_running_is_not_unaffected():
    old = {f"m::t{n}": "P" for n in range(5)}
    result = by_test(old, {"m::t0": "P", "m::t1": "P"})
    assert (result["label"], result["reason"]) == ("could_not_test", "tests_missing_on_new")
    assert "): m::t2" in explain(result)
    kept = by_test(old, {f"m::t{n}": "P" for n in range(4)})
    assert kept["label"] == "unaffected" and "): m::t4" in explain(kept)
    # Only the names changed, because they contain the library's version.
    renamed = by_test({"m::a[1.0]": "P", "m::b[1.0]": "P", "m::c": "P"}, {"m::a[2.0]": "P", "m::b[2.0]": "P", "m::c": "P"})
    assert renamed["label"] == "unaffected"


def test_numbers_in_parameters_are_not_addresses():
    result = by_test({"m::f[0x10]": "P", "m::f[0x20]": "F", "m::ok": "P"}, {"m::f[0x10]": "F", "m::f[0x20]": "F", "m::ok": "P"})
    assert [t["id"] for t in result["tests"]["broke"]] == ["m::f[0x10]"]


def test_skipped_tests_are_counted():
    found = run({"m::a": P, "m::b": "skipped"})
    result = verdict([found], [found])
    assert (result["label"], result["skipped"]) == ("unaffected", 1)
    assert "not checked: 1 test." in explain(result)


def test_tests_that_wanted_the_internet_are_counted():
    def side():
        found = run({"m::a": F, "m::b": F, "m::ok": P})
        found[1][0]["message"] = "ConnectError: [Errno -3] Temporary failure in name resolution"
        return [found]
    result = verdict(side(), side())
    assert (result["label"], result["needed_network"], result["skipped"]) == ("already_failing", 1, 0)
    assert "At least 1 of the tests" in explain(result)


def test_changed_parameters_fall_back_to_the_function():
    assert by_test({"m::a[lib-1]": "PP"}, {"m::a[lib-2]": "FF"})["label"] == "broke"
    assert by_test({"m::a[lib-1]": "FF"}, {"m::a[lib-2]": "FF"})["label"] == "could_not_test"


def test_memory_addresses_do_not_rename_tests():
    old = [run({"m::a[<X at 0x7f01>]": P}), run({"m::a[<X at 0x7f02>]": P})]
    assert verdict(old, [run({"m::a[<X at 0x7f03>]": P}), run({"m::a[<X at 0x7f04>]": P})])["label"] == "unaffected"
    assert verdict(old, [run({"m::a[<X at 0x7f03>]": F}), run({"m::a[<X at 0x7f04>]": F})])["label"] == "broke"


GOOD = run({"m::a": P})


@pytest.mark.parametrize("old, new, expected, reason", [
    ([GOOD] * 2, [no_report()] * 2, "broke", "suite_fails"),
    ([GOOD] * 2, [no_report(), GOOD], "flaky", "suite_unsteady"),
    ([no_report(), GOOD], [no_report()] * 2, "flaky", "suite_unsteady"),
    ([no_report()] * 2, [no_report()] * 2, "could_not_test", "suite_fails_on_old"),
    ([run({"m::a": F})] * 2, [no_report()] * 2, "could_not_test", "no_passing_tests"),
    ([no_report(0)], [no_report(0)], "unaffected", "suite_passes"),
    ([no_report(0)], [no_report(1)], "broke", "suite_fails"),
    ([GOOD], [run({}, exit_code=5)], "could_not_test", "no_tests_on_new"),
    ([GOOD], [run({}, exit_code=None)], "could_not_test", "no_tests_on_new"),
    ([GOOD], [run({"m::a": F}, exit_code=None)], "broke", "tests_fail"),
    ([run({}, exit_code=5)], [GOOD], "could_not_test", "no_tests"),
    ([GOOD], [run({"m::a": S})], "could_not_test", "nothing_in_common"),
    ([GOOD], [run(None, "timeout", None, 100)], "broke", "suite_timeout"),
    ([run({"m::a": P}, seconds=80)], [run(None, "timeout", None, 100)], "could_not_test", "new_timeout"),
    ([run(None, "timeout", None, 100)], [GOOD], "could_not_test", "old_timeout"),
    ([GOOD], [run({"m::a": F}, "timeout", None, 100)], "broke", "tests_fail"),  # hung after its report
    ([run({"m::a": P}, "timeout", None, 100)], [GOOD], "unaffected", "tests_pass"),
    ([GOOD], [run(None, "killed", None)], "broke", "suite_killed"),
    ([GOOD], [run(None, "disk_limit", None)], "could_not_test", "new_not_run"),
    ([GOOD] * 2, [run(None, "disk_limit", None), GOOD], "unaffected", "tests_pass"),
])
def test_whole_suite_outcomes(old, new, expected, reason):
    result = verdict(old, new)
    assert (result["label"], result["reason"]) == (expected, reason)


@pytest.mark.parametrize("old, new, reason", [
    ("ok", "resolve_conflict", "version_limits"),
    ("ok", "install_failed", "new_install_failed"),
    ("resolve_conflict", "skipped", "old_version_limits"),
    ("timeout", "skipped", "old_timeout"),
])
def test_not_installed(old, new, reason):
    result = verdict([GOOD] if old == "ok" else [], [], old, new)
    assert (result["label"], result["reason"]) == ("could_not_test", reason)
    assert result["baseline"] == ("clean" if old == "ok" else "unknown")


def test_only_disagreements_are_rerun():
    assert needs_rerun(by_test({"m::a": "P"}, {"m::a": "F"}))
    assert needs_rerun(by_test({"m::a": "F", "m::b": "P"}, {"m::a": "P", "m::b": "P"}))
    assert not needs_rerun(by_test({"m::a": "P"}, {"m::a": "P"}))
    assert not needs_rerun(by_test({"m::a": "F"}, {"m::a": "F"}))
    assert not needs_rerun(by_test({"m::a": "PP"}, {"m::a": "FP"}))


def test_a_single_run_is_marked_unconfirmed():
    once, twice = (by_test({"m::a": "P" * n}, {"m::a": "F" * n}) for n in (1, 2))
    assert not once["confirmed"] and "one run only" in explain(once)
    assert twice["confirmed"] and "one run only" not in explain(twice)


def test_other_changed_packages_are_named():
    assert verdict([GOOD], [GOOD], changes=("Lib", "other"))["other_packages_changed"] == ["other"]


def test_terminal_controls_are_not_printed():
    result = by_test({"m::a\x1b[2J": "P"}, {"m::a\x1b[2J": "F"})
    assert "\x1b" not in explain(result)


def test_labelling_a_directory(tmp_path):
    result = {"spec": {"library": "lib", "dependent": "dep", "limits": {"test_seconds": 9}}, "sides": {}}
    for side, outcome in (("old", P), ("new", F)):
        data, tests = run({"m::a": outcome})
        result["sides"][side] = {"prepare": {"status": "ok"}, "runs": [data]}
        where = tmp_path / side / "runs" / "1"
        where.mkdir(parents=True)
        (where / "tests.json").write_text(json.dumps(tests))
    (tmp_path / "result.json").write_text(json.dumps(result))
    assert label_directory(tmp_path)["label"] == "broke"
    assert json.loads((tmp_path / "verdict.json").read_text())["label"] == "broke"


def test_collection_failure_reports_its_cause():
    tests = parse_junit(b"""<testsuites><testcase classname="" name="tests.test_x">
        <error message="collection failure">x.py:1: in f\nE   ImportError: cannot import name 'y'</error>
        </testcase></testsuites>""")
    assert tests[0]["message"] == "ImportError: cannot import name 'y'"


def rechecked(old, new, old_again, new_again, names=("m::a",)):
    """Label whole runs of both sides plus rechecks, each given as one string per test."""
    letters = {"P": P, "F": F, "E": E, "S": S}
    def side(tests):
        count = max((len(s) for s in tests.values()), default=2)
        return [run({name: letters[s[n]] for name, s in tests.items() if s[n] != "-"}) for n in range(count)]
    result = {"spec": {"library": "lib", "dependent": "dep", "limits": {"test_seconds": 100}},
              "sides": {}, "rechecked": list(names)}
    tests = {}
    for name, runs, again in (("old", old, old_again), ("new", new, new_again)):
        runs, again = side(runs), side(again) if again is not None else [no_report()]
        result["sides"][name] = {"prepare": {"status": "ok"}, "runs": [r for r, _ in runs],
                                 "rechecks": [r for r, _ in again]}
        tests[name], tests[f"{name}_rechecks"] = [t for _, t in runs], [t for _, t in again]
    return label(result, tests), settled_by_rechecks(result, tests)


OK = {"m::ok": "P"}


@pytest.mark.parametrize("old, new, old_again, new_again, expected, kind, settled", [
    ("P", "F", "PPPP", "FFFF", "broke", "broke", True),
    ("P", "F", "PPPP", "PPFP", "flaky", "flaky", True),  # random even alone
    ("P", "F", "PFPP", "FFFF", "flaky", "flaky", True),
    ("P", "F", "PPPP", "PPPP", "flaky", "unconfirmed", False),  # needs its neighbours, or random
    ("P", "F", "FFFF", "FFFF", "flaky", "unconfirmed", False),
    ("P", "F", "----", "----", "flaky", "unconfirmed", False),  # was not found again
    ("F", "P", "FFFF", "PPPP", "unaffected", "fixed", True),
    ("F", "P", "PPPP", "PPPP", "flaky", "unconfirmed", False),
])
def test_rechecks_after_one_whole_run(old, new, old_again, new_again, expected, kind, settled):
    result, done = rechecked({"m::a": old, **OK}, {"m::a": new, **OK}, {"m::a": old_again}, {"m::a": new_again})
    assert (result["label"], done) == (expected, settled)
    assert [t["id"] for t in result["tests"][kind]] == ["m::a"]
    assert result["counts"]["passing"] == 1  # not having been repeated is not held against a test
    assert result["runs"] == {"old": 1, "new": 1} and result["rechecks"] == 4 and result["confirmed"]


def test_whole_suite_overrules_rechecks():
    ok = {"m::ok": "PPPPP"}
    result, _ = rechecked({"m::a": "PPPPP", **ok}, {"m::a": "FFFFF", **ok}, {"m::a": "PPPP"}, {"m::a": "PPPP"})
    assert result["label"] == "broke"
    assert result["tests"]["broke"][0]["only_in_full_suite"]
    assert result["tests"]["broke"][0]["new"] == {"failed": 5}
    assert "only as part of the whole suite" in result["summary"]
    result, done = rechecked({"m::a": "PP"}, {"m::a": "FP"}, {"m::a": "PP"}, {"m::a": "PP"})
    assert (result["label"], done) == ("flaky", True)


def test_one_confirmed_break_settles_the_label():
    names = ("m::a", "m::b")
    result, done = rechecked({"m::a": "P", "m::b": "P"}, {"m::a": "F", "m::b": "F"},
                             {"m::a": "PP", "m::b": "PP"}, {"m::a": "FF", "m::b": "PP"}, names)
    assert (result["label"], done) == ("broke", True)
    assert (result["counts"]["broke"], result["counts"]["unconfirmed"]) == (1, 1)


def test_unusable_rechecks_are_ignored():
    result, done = rechecked({"m::a": "P"}, {"m::a": "F"}, {"m::a": "PP"}, None)
    assert (result["label"], result["confirmed"], done) == ("broke", False, False)
    assert "rechecks" not in result


def test_rechecking_a_file_that_does_not_load():
    # On the old side the file loads, so there is nothing to report about it.
    old, new = {"tests.t::a": "P"}, {"::tests.t": "E"}
    result, done = rechecked(old, new, {}, {"::tests.t": "EE"}, ["::tests.t"])
    assert (result["label"], done, result["confirmed"]) == ("broke", True, True)
    assert result["counts"]["not_compared"] == 1
    result, done = rechecked(old, new, {}, {}, ["::tests.t"])
    assert (result["label"], done) == ("flaky", False)


def test_which_tests_are_rechecked():
    def names(old, new):
        sides = {"old": old, "new": new}
        result = {"spec": {"library": "lib", "dependent": "dep", "limits": {"test_seconds": 100}},
                  "sides": {s: {"prepare": {"status": "ok"}, "runs": [run(t)[0]]} for s, t in sides.items()}}
        return names_to_recheck(result, {s: [run(t)[1]] for s, t in sides.items()})
    assert names({"m::a": P, "m::b": F, "m::c": F, "m::d": P}, {"m::a": F, "m::b": F, "m::c": P, "m::d": P}) \
        == ["m::a", "m::c"]
    assert names({"m::a[lib-1]": P}, {"m::a[lib-2]": F}) == ["m::a[lib-1]", "m::a[lib-2]"]
    assert names({"tests.t::a": P}, {"::tests.t": E}) == ["::tests.t"]
    assert names({"m::a": P}, {"m::a": F, "pytest::internal": E}) == []
