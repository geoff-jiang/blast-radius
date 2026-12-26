"""Runs inside the sandbox: work out what a release changed and which projects use it.

Nothing is imported or run. Archives are read in memory and their Python files
are parsed. The same archives always give the same answer.
"""
import ast
import builtins
import json
import re
import sys
import tarfile
import zipfile
from pathlib import PurePosixPath

MAX_FILE = 2 * 1024 * 1024
MAX_TOTAL = 80 * 1024 * 1024
MAX_USES = 40
# From worst to least. A project is judged by the worst thing it uses.
KINDS = ["removed", "signature", "default", "code", "indirect"]
NOT_SHIPPED = {"test", "tests", "testing", "doc", "docs", "example", "examples", "benchmarks", "scripts"}
# Methods that everything has say nothing about whose object it is.
COMMON = {name for kind in (str, bytes, dict, list, set, int, type, type(open), Exception) for name in dir(kind)}
COMMON |= set(dir(builtins)) | {"read", "write", "close", "open", "run", "name", "path", "send", "start", "stop", "flush", "save", "load"}


COMPILED = (".so", ".pyd", ".dylib")
COMPILED_SOURCE = (".pyx", ".rs", ".c", ".cc", ".cpp", ".cxx", ".f", ".f90")


def compiled_files(path):
    """The files in an archive whose code cannot be compared here: extension modules, or what they are built from."""
    if path.endswith((".whl", ".zip")):
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    else:
        with tarfile.open(path) as t:
            names = [info.name for info in t if info.isreg()]
    return sorted(name for name in names if name.endswith(COMPILED)
                  or (not path.endswith(".whl") and name.endswith(COMPILED_SOURCE)
                      and not NOT_SHIPPED & set(PurePosixPath(name).parts)))


def compiled_imports(names):
    """What a wheel's extension modules are imported as, for a library that has no Python file of its own."""
    first = {PurePosixPath(name).parts[0].split(".")[0] for name in names if name.endswith(COMPILED)
             and not PurePosixPath(name).parts[0].endswith((".libs", ".dylibs", ".data"))}
    return {name for name in first if name.isidentifier()}


def python_files(path):
    """Yield (path, source) for the Python files in a wheel or source archive."""
    total = 0
    if path.endswith((".whl", ".zip")):
        with zipfile.ZipFile(path) as z:
            for info in sorted(z.infolist(), key=lambda i: i.filename):
                if info.filename.endswith(".py") and info.file_size <= MAX_FILE and total < MAX_TOTAL:
                    total += info.file_size
                    with z.open(info) as f:
                        yield info.filename, f.read(MAX_FILE)
    else:
        with tarfile.open(path) as t:
            for info in t:
                if info.isreg() and info.name.endswith(".py") and info.size <= MAX_FILE and total < MAX_TOTAL:
                    total += info.size
                    yield info.name, t.extractfile(info).read()


def modules(files, wheel):
    """Map each file to the module it is imported as. Returns {module: (path, source)}."""
    files = dict(files)
    if wheel:
        roots = {""}
    else:
        packages = {str(PurePosixPath(p).parent) for p in files if p.endswith("/__init__.py")}
        roots = {str(PurePosixPath(p).parent) for p in packages if str(PurePosixPath(p).parent) not in packages}
        roots |= {str(PurePosixPath(p).parent) for p in files if PurePosixPath(p).parent.name == "src"}
        if not roots:  # one or more plain modules beside setup.py
            roots = {str(PurePosixPath(p).parent) for p in files if len(PurePosixPath(p).parts) == 2}
    found = {}
    for path, source in files.items():
        for root in roots:
            if root and not path.startswith(root + "/"):
                continue
            parts = PurePosixPath(path[len(root):].lstrip("/")).with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            if not parts or parts[0] in NOT_SHIPPED | {"setup", "conftest", "src"} or not all(p.isidentifier() for p in parts):
                continue
            if "tests" not in parts:  # some libraries ship their own
                found[".".join(parts)] = (path, source)
    return found


def parse(source):
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def statements(body):
    """Statements that run on import, also inside "if" and "try"."""
    for node in body:
        yield node
        for part in ("body", "orelse", "finalbody"):
            if isinstance(node, (ast.If, ast.Try, ast.With)):
                yield from statements(getattr(node, part, []))
        for handler in getattr(node, "handlers", []):
            yield from statements(handler.body)


def dump(nodes):
    return "\n".join(ast.dump(node, annotate_fields=False) for node in nodes)


def code(node):
    """The body without its docstring, so that only what runs is compared."""
    body = node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    return dump(body) + dump(node.decorator_list)


def signature(node):
    a = node.args
    positional = [arg.arg for arg in a.posonlyargs + a.args]
    defaults = dict(zip(positional[len(positional) - len(a.defaults):], map(ast.dump, a.defaults)))
    defaults.update({arg.arg: ast.dump(value) for arg, value in zip(a.kwonlyargs, a.kw_defaults) if value})
    return {"positional": positional, "only": len(a.posonlyargs), "keyword": [arg.arg for arg in a.kwonlyargs],
            "defaults": defaults, "args": a.vararg is not None, "kwargs": a.kwarg is not None}


def compare_signatures(old, new):
    """Return "signature" if a call that worked may now fail, "default" if one may now mean something else."""
    before, after = old["positional"], new["positional"]
    names = {*after[new["only"]:], *new["keyword"]}
    fails = (
        (before != after[:len(before)] and not (new["args"] and after == before[:len(after)]))
        or (not new["kwargs"] and not {*before[old["only"]:], *old["keyword"]} <= names)
        or any(name not in new["defaults"] for name in [*after[len(before):], *new["keyword"]]
               if name not in old["positional"] + old["keyword"])
        or any(name in old["defaults"] and name not in new["defaults"] for name in after + new["keyword"])
        or (old["args"] and not new["args"]) or (old["kwargs"] and not new["kwargs"]))
    if fails:
        return "signature"
    if any(new["defaults"].get(name, value) != value for name, value in old["defaults"].items()):
        return "default"
    return None


FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def overload(node):
    """Typing only: the real definition follows."""
    return any((chain(d) or "").split(".")[-1] == "overload" for d in node.decorator_list)


def targets(node):
    if isinstance(node, ast.Assign):
        return [t.id for t in node.targets if isinstance(t, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def value(node):
    return ast.dump(node.value) if node.value else ""


class Library:
    """What each module of one version defines, and what it passes on from elsewhere."""

    def __init__(self, found):
        self.modules, self.names, self.aliases, self.stars, self.nodes = set(found), {}, {}, {}, {}
        self.on_request = {}  # {module: the strings in it}, for modules with their own __getattr__
        for module in list(found):  # packages without an __init__.py
            while "." in module:
                module = module.rpartition(".")[0]
                self.modules.add(module)
        for module, (path, source) in sorted(found.items()):
            tree = parse(source)
            if tree:
                self._read(module, path.endswith("/__init__.py"), tree)

    def _read(self, module, package, tree):
        if any(isinstance(node, FUNCTION) and node.name == "__getattr__" for node in tree.body):
            self.on_request[module] = {node.value for node in ast.walk(tree)
                                       if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        for node in statements(tree.body):
            if isinstance(node, FUNCTION) and not overload(node):
                self._add(module, node.name, node, {"signature": signature(node), "code": code(node)})
            elif isinstance(node, ast.ClassDef):
                members = {}
                for item in statements(node.body):
                    if isinstance(item, FUNCTION) and not overload(item):
                        members[item.name] = {"signature": signature(item), "code": code(item)}
                    for name in targets(item):
                        members[name] = {"code": value(item)}
                self._add(module, node.name, node, {
                    "members": members, "code": dump(node.bases) + dump(node.keywords) + dump(node.decorator_list)})
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = module.split(".") if package else module.split(".")[:-1]
                    parts = parts[:len(parts) - node.level + 1]
                    base = ".".join([*parts, *([node.module] if node.module else [])])
                for alias in node.names:
                    if alias.name == "*":
                        self.stars.setdefault(module, []).append(base)
                    else:
                        self.aliases[module, alias.asname or alias.name] = f"{base}.{alias.name}"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.aliases[module, alias.asname or alias.name.split(".")[0]] = \
                        alias.name if alias.asname else alias.name.split(".")[0]
            for name in targets(node):
                if name != "__all__":
                    self._add(module, name, node, {"code": value(node)})

    def _add(self, module, name, node, entry):
        # The same name in "if" and "else" is one thing with two bodies.
        if (module, name) in self.names:
            entry = {**self.names[module, name], "code": self.names[module, name]["code"] + entry["code"]}
        self.names[module, name] = entry
        self.nodes.setdefault((module, name), []).append(node)

    def resolve(self, dotted, depth=0):
        """Follow a dotted path to where it is defined: (module, name, rest), (module, None, ()) or None."""
        if depth > 12:
            return None
        parts = dotted.split(".")
        for cut in range(len(parts), 0, -1):
            module = ".".join(parts[:cut])
            if module not in self.modules:
                continue
            if cut == len(parts):
                return module, None, ()
            name, rest = parts[cut], parts[cut + 1:]
            if (module, name) in self.names:
                return module, name, tuple(rest)
            if (module, name) in self.aliases:
                target = self.aliases[module, name]
                if target != f"{module}.{name}":
                    return self.resolve(".".join([target, *rest]), depth + 1)
            for star in self.stars.get(module, []):
                found = self.resolve(".".join([star, name, *rest]), depth + 1)
                if found:
                    return found
            return None
        return None

    def used(self, dotted):
        """Like resolve, for code outside the library, which gets a package's own name before a module called the same.

        After "from .thing import thing" in lib/__init__.py, lib.thing is the class and not the module.
        """
        found = self.resolve(dotted)
        if found and found[1]:
            return found
        parts = dotted.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            module, name, rest = ".".join(parts[:cut]), parts[cut], parts[cut + 1:]
            if module not in self.modules or f"{module}.{name}" not in self.modules:
                continue
            alias = self.aliases.get((module, name))
            sources = [alias] if alias else [f"{star}.{name}" for star in self.stars.get(module, [])]
            hiding = (module, name, tuple(rest)) if (module, name) in self.names else next(filter(None, (
                self.resolve(".".join([source, *rest])) for source in sources if source != f"{module}.{name}")), None)
            if hiding and hiding[1] and self._has(*hiding):
                return hiding
        return found

    def _has(self, module, name, rest):
        """Whether a class seems to have the member that is asked of it. Other things have none that we know of."""
        if not rest:
            return True
        members = self.names[module, name].get("members")
        return members is not None and (rest[0] in members or inherited(self, (module, name), rest[0]))

    def serves(self, dotted, depth=0):
        """Whether a module with its own __getattr__ seems to provide this, as for old names that still work."""
        parts = dotted.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            module, name = ".".join(parts[:cut]), parts[cut]
            if module in self.modules:
                alias = self.aliases.get((module, name))
                if alias and depth < 12 and alias != f"{module}.{name}":
                    return self.serves(".".join([alias, *parts[cut + 1:]]), depth + 1)
                return name in self.on_request.get(module, ())
        return False

    def relies_on(self, module, name):
        """Other things in this library that the code of one refers to."""
        found = set()
        for node in self.nodes[module, name]:
            for used in ast.walk(node):
                dotted = chain(used)
                if dotted:
                    where = self.resolve(f"{module}.{dotted}")
                    if where and where[1] and where[:2] != (module, name):
                        found.add(where[:2])
        return found


def chain(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None


def compare(old, new):
    """Return {(module, name): {"kind", "members"}} for what changed, by where the old version defines it."""
    changes = {}
    for (module, name), before in sorted(old.names.items()):
        where = new.resolve(f"{module}.{name}")
        if not where or not where[1] or where[2]:
            kind = "code" if new.serves(f"{module}.{name}") else "removed"
            changes[module, name] = {"kind": kind, "members": {}}
            continue
        after = new.names[where[:2]]
        kind = compare_entry(before, after)
        members = {}
        for member, entry in before.get("members", {}).items():
            if "members" not in after:
                break
            if member not in after["members"]:
                members[member] = "code" if inherited(new, where[:2], member) else "removed"
            else:
                found = compare_entry(entry, after["members"][member])
                if found:
                    members[member] = found
        if members.get("__init__") in ("signature", "default"):
            kind = members["__init__"]
        elif members:
            kind = kind or "code"
        if kind:
            changes[module, name] = {"kind": kind, "members": members}
    return changes


def inherited(library, where, member, depth=0):
    if depth > 8:
        return False
    for node in library.nodes[where]:
        for base in getattr(node, "bases", []):
            dotted = chain(base)
            found = library.resolve(f"{where[0]}.{dotted}") if dotted else None
            if not found or not found[1]:
                if dotted not in ("object", "Exception"):
                    return True  # defined outside the library, so nobody can say
            elif member in library.names[found[:2]].get("members", {}) or inherited(library, found[:2], member, depth + 1):
                return True
    return False


def compare_entry(before, after):
    if ("signature" in before) != ("signature" in after) or ("members" in before) != ("members" in after):
        return "signature"
    if "signature" in before:
        found = compare_signatures(before["signature"], after["signature"])
        if found:
            return found
        if before["signature"] != after["signature"]:
            return "code"
    return "code" if before["code"] != after["code"] else None


def affected(library, changes, steps=2):
    """Things that did not change but rely on something that did: {(module, name): (module, name)}."""
    relies = {key: library.relies_on(*key) for key in library.names}
    reached, frontier = {}, set(changes)
    for _ in range(steps):
        following = {}
        for key, others in sorted(relies.items()):
            hit = sorted(others & frontier)
            if hit and key not in changes and key not in reached:
                following[key] = reached.get(hit[0], hit[0])
        reached.update(following)
        frontier = set(following)
    return reached


def uses(tree, tops):
    """Yield (dotted, line, whether it must be a module) for each mention of the library in one file."""
    bound = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in tops:
                    bound[alias.asname or alias.name.split(".")[0]] = \
                        alias.name if alias.asname else alias.name.split(".")[0]
                    yield alias.name, node.lineno, True
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module and node.module.split(".")[0] in tops:
            yield node.module, node.lineno, True
            for alias in node.names:
                if alias.name != "*":
                    bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
                    yield f"{node.module}.{alias.name}", node.lineno, False
    if bound:
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                first, _, rest = (chain(node) or "").partition(".")
                if first in bound:
                    yield f"{bound[first]}.{rest}", node.lineno, False


def look(files, tops, old, new, changes, indirect, dropped):
    """What one project uses that changed. Returns (uses, whether it uses the library at all)."""
    found, any_use = {}, False

    def note(what, kind, path, line, by_name=False):
        entry = {"what": what, "kind": kind, "where": f"{path}:{line}", **({"by_name": True} if by_name else {})}
        if what not in found or KINDS.index(kind) < KINDS.index(found[what]["kind"]):
            found[what] = entry

    # Members that are gone or are called differently, for objects whose class we cannot see.
    loud = {}
    for (module, name), change in sorted(changes.items()):
        for member, kind in change["members"].items():
            if kind in ("removed", "signature") and member not in COMMON and not member.startswith("_"):
                loud.setdefault(member, (f"{module}.{name}.{member}", kind))
    for path, source in sorted(files):
        if set(PurePosixPath(path).parts[:-1]) & {"tests", "test"}:
            continue
        if not any(top.encode() in source for top in [*tops, *dropped]):
            continue
        tree = parse(source)
        if not tree:
            continue
        for name, package in dropped.items():
            for _, line, _ in uses(tree, {name}):
                note(f"{package} (no longer required)", "removed", path, line)
        mentions = sorted(set(uses(tree, tops)))
        if not mentions:
            continue
        any_use = True
        attributes = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                attributes.setdefault(node.attr, node.lineno)
        for dotted, line, module in mentions:
            before = old.resolve(dotted) if module else old.used(dotted)
            after = new.resolve(dotted) if module else new.used(dotted)
            # A class that is gone can leave behind the module that had its name.
            gone = (not after or bool(before and before[1] and not after[1])) and not new.serves(dotted)
            if not before:
                if gone and old.serves(dotted):
                    note(dotted, "removed", path, line)
                continue
            if gone:
                note(dotted, "removed", path, line)
                continue
            if not before[1]:
                continue
            key, what = before[:2], ".".join(before[:2])
            change = changes.get(key)
            if change:
                kind = change["kind"] if change["kind"] != "removed" else "code"
                note(what, kind, path, line)
                for member, member_kind in change["members"].items():
                    if member in attributes and not member.startswith("__"):
                        note(f"{what}.{member}", member_kind, path, attributes[member])
            elif key in indirect:
                note(f"{what} (relies on {'.'.join(indirect[key])})", "indirect", path, line)
        for member, (what, kind) in loud.items():
            if member in attributes and what not in found:
                note(what, kind, path, attributes[member], by_name=True)
    ordered = sorted(found.values(), key=lambda use: (KINDS.index(use["kind"]), "by_name" in use, use["what"]))
    return ordered[:MAX_USES], any_use


def allows(requirements, version):
    """Whether a project's own limits admit this version, or None if that cannot be told."""
    try:
        from pip._vendor.packaging.requirements import Requirement
        return all(Requirement(line).specifier.contains(version, prereleases=True) for line in requirements)
    except Exception:
        return None


def main(folder="/input", out="/out/scan.json"):
    with open(f"{folder}/scan.json") as f:
        job = json.load(f)
    sides = {}
    for side in ("old", "new"):
        path = f"{folder}/{job[side]}"
        sides[side] = modules(python_files(path), path.endswith(".whl"))
    old, new = Library(sides["old"]), Library(sides["new"])
    compiled = {side: compiled_files(f"{folder}/{job[side]}") for side in ("old", "new")}
    tops = {module.split(".")[0] for module in sides["old"]}
    if job["old"].endswith(".whl"):
        tops |= compiled_imports(compiled["old"])
    changes = compare(old, new)
    indirect = affected(old, changes)
    dropped = {}
    for package, archive in job["dropped"].items():
        path = f"{folder}/{archive}"
        for module in modules(python_files(path), path.endswith(".whl")):
            dropped[module.split(".")[0]] = package
    projects = {}
    for name, project in job["projects"].items():
        try:
            found, any_use = look(list(python_files(f"{folder}/{project['archive']}")),
                                  tops, old, new, changes, indirect, dropped)
        except (OSError, ValueError, EOFError, tarfile.TarError, zipfile.BadZipFile, RuntimeError, NotImplementedError,
                RecursionError, MemoryError) as exc:
            projects[name] = {"error": repr(exc)[:200]}
            continue
        projects[name] = {"uses": found, "uses_library": any_use,
                          "allows_new": allows(project["requirements"], job["new_version"])}
    listed = [{"what": ".".join(key), "kind": change["kind"],
               "members": {k: v for k, v in change["members"].items() if not re.match(r"_[^_]", k)}}
              for key, change in changes.items()]
    defined = {name for _, name in old.names}
    listed += [{"what": f"{module}.{name}", "kind": "removed", "members": {}}
               for module, names in sorted(old.on_request.items()) if module in new.modules
               for name in sorted(names & defined) if not old.resolve(f"{module}.{name}")
               and not new.resolve(f"{module}.{name}") and not new.serves(f"{module}.{name}")]
    listed += [{"what": module, "kind": "removed", "members": {}} for module in sorted(old.modules - new.modules)]
    with open(out, "w") as f:
        json.dump({"modules": len(sides["old"]), "imports": sorted(tops), "changes": listed,
                   "compiled": sorted({*compiled["old"], *compiled["new"]}), "projects": projects}, f)


if __name__ == "__main__":
    sys.setrecursionlimit(5000)
    main()
