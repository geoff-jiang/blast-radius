"""Work out what one failure says: which change caused it, and whose code it happened in.

Everything comes from the saved error message and traceback. When they do not
settle a question, the answer is UNCLEAR rather than a guess.
"""
import re
from dataclasses import dataclass, field

from .labels import ADDRESS

# Where a failure happened.
PROJECT = "project"      # the dependent's own code
TESTS = "tests"          # its tests, docs or examples, which called the library wrongly
PACKAGE = "package"      # another package that uses the library
UNCLEAR = "unclear"

TEST_DIRS = {"test", "tests", "doc", "docs", "docs_src", "example", "examples"}
TEST_FILE = re.compile(r"(test_.*|.*_test|tests?|conftest)\.py")

PYTEST_FRAME = re.compile(r"(\S+\.py):(\d+): ?")
PYTHON_FRAME = re.compile(r'\s*File "([^"]+\.py)", line (\d+)')
CHAINED = re.compile(r"^(?:During handling of the above exception|The above exception was the direct cause).*$", re.M)

WRAPPED = re.compile(r'failed on (?:setup|teardown) with "(.*)"', re.S)
# click's test runner catches exceptions and only shows them in its result.
CAUGHT = re.compile(r"""<Result (\w+)\((?P<quote>['"])(.*?)(?P=quote)\)>""")
EXCEPTION = re.compile(r"((?:\w+\.)*[A-Z]\w*): ")


@dataclass(frozen=True)
class Frame:
    path: str       # relative to the project for its own files
    line: int
    owner: str      # "project", "tests", "library", "package" or "python"
    package: str | None = None


@dataclass
class Cause:
    key: tuple                                  # failures with the same key share a cause
    names: set = field(default_factory=set)     # what to name in the title
    direct: bool = True                         # the message itself shows the library was used wrongly


@dataclass(frozen=True)
class Location:
    where: str
    package: str | None = None      # for PACKAGE, the package it happened in
    why: str | None = None          # for UNCLEAR, what is missing
    frame: Frame | None = None      # the nearest line in the project or its tests


def analyse(message, traceback, library, dependent, module=None):
    """Return (cause or None, location) for one failed test. `module` is the library's import name."""
    module = module or library
    cause = find_cause(message)
    location = locate(read_frames(traceback, module, dependent), message, cause, module)
    # A package's own exception is only a cause if the failure happened there.
    # Otherwise it is an assertion helper's, or the library's answer to a bad request.
    if cause and cause.key[0] == "raised" and cause.key[2] not in (normalize(dependent), location.package):
        cause = None
    return cause, location


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def clean(message):
    message = ADDRESS.sub("0x", (message or "").strip())
    wrapped = WRAPPED.fullmatch(message)
    return wrapped[1] if wrapped else message


def read_frames(traceback, library, dependent):
    """List a traceback's frames, outermost first. In a chain, only the last exception counts."""
    frames = []
    for line in CHAINED.split(traceback or "")[-1].splitlines():
        match = PYTEST_FRAME.match(line) or PYTHON_FRAME.match(line)
        if match:
            frames.append(_frame(match[1], int(match[2]), library, dependent))
    return frames


def _frame(path, line, library, dependent):
    _, installed, inside = path.rpartition("/site-packages/")
    if installed:
        # Strangers choose their own file names, and this one is shown as plain text.
        package = re.sub(r"[^a-z0-9-]", "?", normalize(inside.split("/")[0].removesuffix(".py")))
        if package == normalize(library):
            return Frame(inside, line, "library", package)
        if package != normalize(dependent):
            return Frame(inside, line, "package", package)
        path = inside
    path = path.removeprefix("/work/src/")
    if path.startswith("/") or ".." in path.split("/"):
        return Frame(path, line, "python")
    *folders, name = path.split("/")
    tests = TEST_DIRS.intersection(folders) or TEST_FILE.fullmatch(name)
    return Frame(path, line, "tests" if tests else "project")


def find_cause(message):
    """Recognize the kind of change behind an error message. None if it does not say."""
    message = clean(message)
    caught = CAUGHT.search(message)
    if caught:
        cause = _direct_cause(caught[3])
        if cause:
            cause.direct = False    # the traceback stops at the test that looked at the result
            return cause
    # An assertion can quote any text, so only trust a message that starts with the exception.
    exception = EXCEPTION.match(message)
    if exception and exception[1] != "AssertionError":
        cause = _direct_cause(message[exception.end():])
        if cause:
            return cause
        if "." in exception[1]:
            package = normalize(exception[1].split(".")[0])
            return Cause(("raised", exception[1], package), {exception[1]}, direct=False)
    if _differs_in_spacing(message):
        return Cause(("spacing",), direct=False)
    return None


def _direct_cause(text):
    if match := re.match(r"(?:([\w.]+)\(\) )?got an unexpected keyword argument '(\w+)'", text):
        return Cause(("argument", match[2]), {_callable(match[1])} if match[1] else set())
    if match := re.match(r"([\w.]+)\(\) (?:takes .* positional arguments? but|missing \d+ required )", text):
        return Cause(("signature", _callable(match[1]).split(".")[-1]), {_callable(match[1])})
    if match := re.match(r"cannot import name '(\w+)' from (?:partially initialized module )?'([\w.]+)'", text):
        return Cause(("names", match[2]), {match[1]})
    if match := re.match(r"module '([\w.]+)' has no attribute '(\w+)'", text):
        return Cause(("names", match[1]), {match[2]})
    if match := re.match(r"No module named '([\w.]+)'", text):
        return Cause(("module", match[1]))
    if match := re.match(r"property '(\w+)' of '(\w+)' object has no setter", text):
        return Cause(("read-only", match[2], match[1]))
    if match := re.match(r"(?:type object )?'(\w+)' (?:object )?has no attribute '(\w+)'", text):
        if match[1] != "NoneType":
            return Cause(("attribute", match[1], match[2]))
    return None


def _callable(name):
    return name.removesuffix(".__init__")


def _differs_in_spacing(message):
    match = re.match(r"(?:AssertionError: )?assert (.+?) == (.+)", message)
    if not match:
        return False
    left, right = match[1], match[2].split(" Differing items:")[0]
    return left != right and "".join(left.split()) == "".join(right.split())


def locate(frames, message, cause, library):
    """Say whose code a failure happened in."""
    own = next((f for f in reversed(frames) if f.owner in ("project", "tests")), None)
    if not frames:
        return Location(UNCLEAR, why="no traceback was saved")
    steps = [f for f in frames if f.owner != "python"]
    for at in range(len(steps) - 1, -1, -1):
        frame = steps[at]
        if frame.owner == "project":
            return Location(PROJECT, frame=own)
        if frame.owner == "package" and _touches_library(steps, at, message, library):
            return Location(PACKAGE, package=frame.package, frame=own)
        if frame.owner == "tests":
            if cause and cause.direct and at == len(steps) - 1:
                return Location(TESTS, frame=own)
            return Location(UNCLEAR, why="a test's own check failed, and that does not show "
                                         "whether the project or the test is at fault", frame=own)
    return Location(UNCLEAR, why="the traceback shows none of the project's files")


def _touches_library(steps, at, message, library):
    """Whether this package was called by the library, called it, or failed on its name.

    Other packages in a traceback are only passing the failure along, such as an
    assertion helper.
    """
    package = steps[at].package
    inner = next((f for f in steps[at + 1:] if f.package != package), None)
    outer = next((f for f in reversed(steps[:at]) if f.package != package), None)
    if (inner and inner.owner == "library") or (outer and outer.owner == "library"):
        return True
    module = re.escape(library.lower().replace("-", "_"))
    return inner is None and re.search(rf"\b{module}\b", clean(message).lower()) is not None


def title(key, names):
    """One line of Markdown for a cause."""
    listed = ", ".join(f"`{name}`" for name in sorted(names))
    match key:
        case ("argument", name):
            return f"`{name}=` is no longer accepted" + (f" by {listed}" if names else "")
        case ("signature", _):
            return f"Calls to {listed} no longer match its arguments"
        case ("names", module):
            return f"`{module}` no longer has {listed}"
        case ("module", module):
            return f"The module `{module}` is gone"
        case ("read-only", owner, name):
            return f"`{owner}.{name}` can no longer be set"
        case ("attribute", owner, name):
            return f"`{owner}` no longer has `{name}`"
        case ("raised", name, package):
            return f"`{package}` raises `{name.split('.')[-1]}`"
        case ("spacing",):
            return "Output differs only in spacing"
