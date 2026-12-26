"""What a release changed, who uses it, and which projects are chosen."""
import io
import json
import zipfile

import pytest

from blast_radius import choose, dependents, sources
from blast_radius.container import scan
from blast_radius.spec import parse_spec


def library(**sources):
    """A library called lib. Keys are module names, with __ for a dot."""
    return scan.Library({name.replace("__", "."): (f"{name.replace('__', '/')}{'/__init__' if name == 'lib' else ''}.py",
                                                   source.encode()) for name, source in sources.items()})


def kinds(old, new):
    changes = scan.compare(library(lib=old), library(lib=new))
    return {name: change["kind"] for (_, name), change in changes.items()}


@pytest.mark.parametrize("old, new, kind", [
    ("def f(a): return a", "def f(a):\n    '''Docs.'''\n    # comment\n    return a", None),
    ("def f(a): return a", "def f(a: int) -> int: return a", None),
    ("def f(a): return a", "def f(a): return -a", "code"),
    ("def f(a): return a", "def f(a, b=1): return a", "code"),
    ("def f(a): return a", "def f(a, b): return a", "signature"),
    ("def f(a, b): return a", "def f(b, a): return a", "signature"),
    ("def f(a, b=1): return a", "def f(a, *, b=1): return a", "signature"),
    ("def f(a, b=1): return a", "def f(a, b=2): return a", "default"),
    ("def f(a, b=1): return a", "def f(a, b): return a", "signature"),
    ("def f(a, b=1): return a", "def f(a, **kw): return a", "signature"),
    ("def f(a): return a", "", "removed"),
    ("def f(a): return a", "from lib.other import f", "removed"),
    ("f = 1", "f = 2", "code"),
    ("def f(a): return a", "f = 2", "signature"),
    ("class f:\n def m(self): return 1", "class f:\n def m(self): return 2", "code"),
    ("class f:\n def __init__(self): pass", "class f:\n def __init__(self, a): pass", "signature"),
])
def test_kinds_of_change(old, new, kind):
    assert kinds(old, new).get("f") == kind


def test_typing_overloads_are_not_the_definition():
    new = "@typing.overload\ndef f(a: int): ...\n@overload\ndef f(a: str): ...\ndef f(a): return a"
    assert kinds("def f(a): return a", new) == {}


def test_something_that_moved_is_not_gone():
    old = library(lib="from .a import f", lib__a="def f(): return 1", lib__b="")
    new = library(lib="from .b import f", lib__a="from .b import *", lib__b="def f(): return 1")
    assert scan.compare(old, new) == {}


def test_names_served_by_module_getattr():
    plain = library(lib="class Thing: pass\nclass Old: pass")
    lazy = library(lib="def __getattr__(name):\n if name == 'Old': return Thing\nclass Thing: pass")
    assert scan.compare(plain, lazy)["lib", "Old"]["kind"] == "code"
    without = library(lib="class Thing: pass")
    changes = scan.compare(lazy, without)
    found, _ = scan.look([("app.py", b"from lib import Old")], {"lib"}, lazy, without, changes, {}, {})
    assert [(use["what"], use["kind"]) for use in found] == [("lib.Old", "removed")]


def test_method_that_a_base_class_still_has_is_not_gone():
    old = "class A:\n def m(self): pass\nclass B(A):\n def m(self): pass\n def n(self): pass"
    new = "class A:\n def m(self): pass\nclass B(A):\n pass"
    change = scan.compare(library(lib=old), library(lib=new))["lib", "B"]
    assert change["members"] == {"m": "code", "n": "removed"}


OLD = library(lib="from .core import gone, moved, Thing, calm\nfrom . import core",
              lib__core="def gone(): pass\ndef moved(a): pass\ndef calm(): pass\n"
                        "class Thing:\n def fetch_rows(self): pass\n def get(self): pass\ndef outer(): return moved(1)")
NEW = library(lib="from .core import moved, Thing, calm\nfrom . import core",
              lib__core="def moved(a, b): pass\ndef calm(): pass\nclass Thing:\n pass\ndef outer(): return moved(1)")


def used(source, dropped=None, path="app/main.py"):
    changes = scan.compare(OLD, NEW)
    found, any_use = scan.look([(path, source.encode())], {"lib"}, OLD, NEW, changes,
                               scan.affected(OLD, changes), dropped or {})
    return [(use["what"], use["kind"], use["where"].split(":")[1]) for use in found], any_use


@pytest.mark.parametrize("source, expected", [
    ("import lib\n\nlib.gone()", [("lib.gone", "removed", "3")]),
    ("from lib import gone as g", [("lib.gone", "removed", "1")]),
    ("import lib.core as c\nc.moved(1)", [("lib.core.moved", "signature", "2")]),
    ("from lib.core import outer", [("lib.core.outer (relies on lib.core.moved)", "indirect", "1")]),
    ("from lib import calm", []),
    ("import lib\ndef f(rows):\n  rows.fetch_rows(); rows.get()", [("lib.core.Thing.fetch_rows", "removed", "3")]),
    ("from lib import Thing\nThing().get()", [("lib.core.Thing.get", "removed", "2")]),
])
def test_uses_are_found_where_they_are(source, expected):
    found, any_use = used(source)
    assert any_use
    assert found[:len(expected)] == expected and (expected or not found)


def test_a_project_without_the_library_uses_nothing():
    assert used("import other\nother.gone()  # like lib") == ([], False)
    assert used("import lib\nlib.gone()", path="app/tests/test_a.py") == ([], False)
    assert used("import lib\ndef") == ([], False)


def test_dropped_requirement_is_found_even_without_the_library():
    assert used("import nacl", {"nacl": "pynacl"})[0] == [("pynacl (no longer required)", "removed", "1")]


@pytest.mark.parametrize("names, wheel, modules", [
    (["pkg/__init__.py", "pkg/a.py", "pkg/tests/test_a.py", "single.py"], True, {"pkg", "pkg.a", "single"}),
    (["p-1/setup.py", "p-1/src/pkg/__init__.py", "p-1/src/pkg/a.py", "p-1/tests/__init__.py"], False, {"pkg", "pkg.a"}),
    (["p-1/setup.py", "p-1/pkg/__init__.py", "p-1/docs/conf.py"], False, {"pkg"}),
    (["p-1/setup.py", "p-1/single.py"], False, {"single"}),
])
def test_modules_of_an_archive(names, wheel, modules):
    assert set(scan.modules([(name, b"") for name in names], wheel)) == modules


def project(name, rank, *uses, allows=True):
    read = {"name": name, "version": "1", "rank": rank, "requirements": ["lib"], "links": {}, "files": []}
    return read, {"uses": [{"what": what, "kind": kind, "where": f"{name}.py:1"} for what, kind in uses],
                  "uses_library": True, "allows_new": allows}


def chosen(count, *projects):
    ranked = choose.rank([read for read, _ in projects], {read["name"]: result for read, result in projects}, count)
    return {p["name"]: p["chosen"] for p in ranked if p["chosen"]}


def test_choice_covers_changes_before_repeating_one():
    popular = [project(f"p{n}", n, ("lib.a", "removed")) for n in range(1, 5)]
    other = project("other", 90, ("lib.b", "code"))
    calm = [project(f"calm{n}", n) for n in (50, 60, 70)]
    assert chosen(5, *calm, other, *popular) == {
        "p1": "covers lib.a", "other": "covers lib.b", "p2": "next in order",
        "calm50": "control: uses nothing that changed", "calm60": "control: uses nothing that changed"}


def test_projects_that_can_upgrade_come_first():
    capped = project("capped", 1, ("lib.a", "removed"), allows=False)
    free = project("free", 500, ("lib.a", "code"))
    assert list(chosen(1, capped, free)) == ["free"]
    assert set(chosen(2, capped, free)) == {"free", "capped"}


def test_some_places_are_kept_for_projects_that_cannot_upgrade_yet():
    free = [project(f"free{n}", n + 10, ("lib.a", "code")) for n in range(8)]
    capped = [project(f"capped{n}", n, ("lib.a", "removed"), allows=False) for n in range(4)]
    names = list(chosen(8, *free, *capped))
    assert [name for name in names if name.startswith("capped")] == ["capped0", "capped1"] and len(names) == 8


def test_one_project_under_two_names_takes_one_place():
    (read, result), (twin, _) = project("a", 1, ("lib.a", "code")), project("b", 2)
    ranked = choose.rank([read, twin], {"a": result, "b": result}, 5)
    assert [(p["chosen"], p["same_code_as"]) for p in ranked] == [("covers lib.a", None), (None, "a")]


@pytest.mark.parametrize("links, version, expected", [
    ({"Docs": "https://github.com/x/docs", "Source": "https://github.com/a/b.git"}, "1.0", ("a/b", "2" * 40)),
    ({"Home": "https://github.com/a/b/tree/main"}, "2.0", ("a/b", "3" * 40)),
    ({"Home": "https://github.com/a/b"}, "3.0", None),
    ({"Home": "https://github.com.evil.example/a/b", "Fund": "https://github.com/sponsors/a"}, "1.0", None),
])
def test_commit_of_a_release_is_looked_up(monkeypatch, links, version, expected):
    refs = f"003e{'1' * 40} refs/tags/v1.0\n0041{'2' * 40} refs/tags/v1.0^{{}}\n003e{'3' * 40} refs/tags/2.0\n0000"

    def answer(url):
        assert url.startswith("https://github.com/a/b/info/refs?")
        return io.BytesIO(refs.encode())
    monkeypatch.setattr(sources, "_open", answer)
    assert sources.tagged_commit(links, "dep", version) == expected


def test_search_widens_only_when_few_projects_are_found(monkeypatch):
    monkeypatch.setattr(dependents, "fetch_json", lambda url: {"rows": [{"project": f"p{n}"} for n in range(9)]})
    monkeypatch.setattr(dependents, "look", lambda library, name: {"name": name, "requirements": ["lib"]})
    monkeypatch.setattr(dependents, "USUAL", 4)
    for enough, top, looked in ((4, None, 4), (5, None, 9), (5, 3, 3)):
        monkeypatch.setattr(dependents, "ENOUGH", enough)
        found, unread, total = dependents.find("lib", top)
        assert [p["rank"] for p in found] == list(range(1, looked + 1)) and (unread, total) == (0, looked)


def test_project_that_could_not_be_read_is_kept_in_the_list():
    read, _ = project("a", 1)
    (ranked,) = choose.rank([read], {}, 5)
    assert ranked["error"] and not ranked["chosen"]


def test_draft_specs_are_valid_and_lift_limits_only_when_needed(tmp_path):
    local = tmp_path / "lib-2.0-py3-none-any.whl"
    local.write_bytes(b"")
    assert choose.version_in_name(local) == "2.0"
    for new, allows in (("2.0", True), (str(local), False)):
        plan = {"library": "lib", "old": "1.0", "new": new, "new_version": "2.0"}
        draft = choose.draft_spec(plan, {"name": "Dep.x", "version": "1", "allows_new": allows,
                                         "requirements": ['lib>=1; extra == "qr"'], "extras": ["qr", "dev"]})
        tests = parse_spec(choose.draft_spec(plan, {"name": "x", "version": "1", "allows_new": True, "requirements": [],
                                                    "extras": ["dev", "test"]}, ("a/b", "0" * 40)))
        assert (tests.source, tests.extras) == ({"github": "a/b", "commit": "0" * 40}, ["test"])
        spec = parse_spec(draft)
        assert (spec.dependent, spec.extras, spec.ignore_limits) == ("dep-x", ["qr"], not allows)
        assert spec.new == ("2.0" if allows else {"path": str(local)})


def test_plan_is_explained_without_terminal_codes():
    read, result = project("a", 7, ("lib.\x1b[2J", "removed"))
    plan = {"library": "lib", "old": "1", "new": "2", "new_version": "2", "looked_through": 10, "unread": 0,
            "depend_on_it": 1, "dropped_requirements": ["dep"], "requirement_changes": ["was dep"], "projects": choose.rank([read], {"a": result}, 3),
            "changes": [{"what": "lib.gone", "kind": "removed", "members": {}}]}
    text = choose.explain(plan)
    assert "\x1b" not in text and "number 7 by downloads" in text and "Removed: lib.gone" in text


def test_scan_reads_archives_and_survives_a_broken_one(tmp_path):
    def wheel(name, **files):
        with zipfile.ZipFile(tmp_path / name, "w") as z:
            for path, source in files.items():
                z.writestr(path.replace("__", "/") + ".py", source)
    wheel("old.whl", lib="def gone(): pass")
    wheel("new.whl", lib="")
    wheel("a.whl", app="import lib\nlib.gone()")
    (tmp_path / "b.whl").write_bytes(b"not a zip")
    (tmp_path / "scan.json").write_text(json.dumps({
        "old": "old.whl", "new": "new.whl", "new_version": "2.0", "dropped": {},
        "projects": {"a": {"archive": "a.whl", "requirements": ["lib<2"]},
                     "b": {"archive": "b.whl", "requirements": ["lib"]}}}))
    scan.main(str(tmp_path), str(tmp_path / "out.json"))
    result = json.loads((tmp_path / "out.json").read_text())
    assert result["projects"]["a"]["uses"][0]["where"] == "app.py:2"
    assert result["projects"]["a"]["allows_new"] is False
    assert "error" in result["projects"]["b"]
