"""The rules of benchmark/RULES.md that decide what counts."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "benchmark"))
import draft  # noqa: E402
import pick  # noqa: E402
import score  # noqa: E402


def files(date, *names, yanked=False):
    return [{"uploaded": f"{date}T00:00:00Z", "name": name, "yanked": yanked} for name in names]


def test_the_latest_major_version_in_the_window_is_compared_with_what_people_had():
    releases = {
        "1.9": files("2024-01-01", "x-1.9-py3-none-any.whl"),
        "2.0": files("2024-02-01", "x-2.0-py3-none-any.whl"),
        "2.5": files("2024-03-01", "x-2.5-py3-none-any.whl"),
        "2.6": files("2024-05-01", "x-2.6-py3-none-any.whl"),  # a backport, out after 3.0
        "3.0rc1": files("2024-03-20", "x-3.0rc1-py3-none-any.whl"),
        "3.0": files("2024-04-01", "x-3.0-py3-none-any.whl"),
        "4.0": files("2026-08-01", "x-4.0-py3-none-any.whl"),  # after the window
    }
    found = pick.newest_major(releases)
    assert (found["old"], found["new"]) == ("2.5", "3.0")


@pytest.mark.parametrize("new, name", [
    ("24.1", "x-24.1-py3-none-any.whl"),  # numbered by date
    ("3.0", "x-3.0-cp312-cp312-manylinux_2_17_x86_64.whl"),
    ("2.1", "x-2.1-py3-none-any.whl"),
])
def test_other_releases_are_left_out(new, name):
    assert pick.newest_major({"2.0": files("2024-01-01", "x-2.0-py3-none-any.whl"), new: files("2024-04-01", name)}) is None


def test_a_requirement_for_older_pythons_or_an_extra_is_not_a_use():
    lines = ["Lib>=1; python_version < '3.10'", "lib; extra == 'all'", "lib>=2"]
    assert pick.always_needs(lines, "lib") == ["lib>=2"]


def test_test_requirements_come_before_development_ones():
    assert draft.prefer(["dev", "docs", "Tests"]) == ["Tests"]
    assert draft.prefer(["dev", "docs"]) == ["dev"]


def test_poetry_requirements_are_translated():
    assert draft.poetry_lines({"python": "^3.9", "a": "^1.2", "b": "*", "c": {"version": ">=2,<3", "extras": ["x"]},
                               "d": {"git": "https://example.org"}}) == ["a>=1.2", "b", "c[x]>=2,<3"]


def test_scores_count_what_was_not_tested_as_missed():
    ids = [f"r/{n}" for n in "abcd"]
    testset = [{"id": i, "release": "r"} for i in ids]
    label = dict(zip(ids, ["broke", "could_not_test", "broke", "unaffected"]))
    expected = {i: {"expected": e, "hits": "users"} for i, e in zip(ids, ["breaks", "breaks", "no sign", "no sign"])}
    truth = {"r/a": {"real": True}, "r/b": {"real": True}, "r/c": {"real": False}}
    choices = {i: {"worst": w, "chosen": None, "pool": 24} for i, w in zip(ids, ["code", None, "code", None])}
    found = score.score(testset, {}, expected, truth, label, choices)
    assert found["Documented breaks caught"].startswith("1 of 2 ")
    assert found["False alarms, of all 'broke' labels"].startswith("1 of 2 ")
    assert found["Breaks that choose points at"].startswith("1 of 2 ")
    assert found["  if 12 were picked at random"] == "1.0 expected"
    assert score.table(testset, expected, truth, label)[2:] == ["| r | 4 | 2 | 1 | 2 | 1 | 1 |"]


def test_a_label_that_nobody_checked_stops_the_score():
    with pytest.raises(SystemExit, match="not checked"):
        score.score([{"id": "r/a", "release": "r"}], {}, {"r/a": {"expected": "no sign", "hits": None}}, {},
                    {"r/a": "broke"}, {})
