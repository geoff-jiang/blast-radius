"""The description of one comparison: a library, two versions, one dependent."""
import json
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path


class SpecError(ValueError):
    pass


NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*")


@dataclass
class Limits:
    prepare_seconds: int = 1800
    test_seconds: int = 1800
    memory_mb: int = 4096
    cpus: float = 2
    pids: int = 1024
    min_free_disk_mb: int = 5120


@dataclass
class Spec:
    library: str
    old: str | dict
    new: str | dict
    dependent: str
    source: dict
    folder: str | None = None
    python: str = "3.12"
    exclude_newer: str | None = None
    extras: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    requirements_files: list[str] = field(default_factory=list)
    extra_requirements: list[str] = field(default_factory=list)
    install: str = "editable"
    ignore_limits: bool = False
    test_command: list[str] = field(default_factory=lambda: ["python", "-m", "pytest"])
    env: dict[str, str] = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)

    def to_dict(self):
        return asdict(self)


def _take(data, where, required, optional):
    if not isinstance(data, dict):
        raise SpecError(f"{where} must be an object")
    unknown = set(data) - set(required) - set(optional)
    if unknown:
        raise SpecError(f"{where}: unknown field {', '.join(sorted(unknown))}")
    missing = set(required) - set(data)
    if missing:
        raise SpecError(f"{where}: missing field {', '.join(sorted(missing))}")
    return data


def _local_path(value, base, where):
    if not isinstance(value, str):
        raise SpecError(f"{where}: path must be a string")
    path = (base / value).resolve()
    if not path.exists():
        raise SpecError(f"{where}: {path} does not exist")
    return str(path)


def _version(value, base, where):
    if isinstance(value, str) and VERSION.fullmatch(value):
        return value
    if isinstance(value, dict) and set(value) == {"path"}:
        return {"path": _local_path(value["path"], base, where)}
    raise SpecError(f'{where} must be a version or {{"path": ...}}')


def _source(value, base):
    where = "dependent.source"
    if not isinstance(value, dict):
        raise SpecError(f"{where} must be an object")
    if set(value) == {"pypi", "version"}:
        if not (NAME.fullmatch(str(value["pypi"])) and VERSION.fullmatch(str(value["version"]))):
            raise SpecError(f"{where}: not a valid project name and version")
        return value
    if set(value) == {"github", "commit"}:
        if not re.fullmatch(r"[\w-]+/[\w.-]+", str(value["github"]), re.ASCII):
            raise SpecError(f"{where}.github must look like owner/repo")
        if not re.fullmatch(r"[0-9a-f]{40}", str(value["commit"])):
            raise SpecError(f"{where}.commit must be a full commit hash, so the run can be repeated")
        return value
    if set(value) == {"path"}:
        return {"path": _local_path(value["path"], base, where)}
    raise SpecError(f"{where} needs pypi+version, github+commit, or path")


def _strings(data, key):
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and "\n" not in v for v in value):
        raise SpecError(f"dependent.{key} must be a list of one-line strings")
    return value


def parse_spec(data, base=Path(".")):
    """Validate a spec. Relative paths are resolved against `base`."""
    _take(data, "spec", ["library", "dependent"], ["python", "exclude_newer", "limits"])
    library = _take(data["library"], "library", ["name", "old", "new"], [])
    dependent = _take(
        data["dependent"], "dependent", ["name", "source"],
        ["folder", "extras", "groups", "requirements_files", "extra_requirements",
         "install", "ignore_limits", "test_command", "env"])
    for where, name in (("library", library["name"]), ("dependent", dependent["name"])):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise SpecError(f"{where}.name is not a valid project name")
    python = data.get("python", "3.12")
    if not isinstance(python, str) or not re.fullmatch(r"3\.\d+(\.\d+)?", python):
        raise SpecError('python must be a string like "3.12"')
    cutoff = data.get("exclude_newer")
    if cutoff is not None:
        try:
            aware = datetime.fromisoformat(cutoff).tzinfo is not None
        except (TypeError, ValueError):
            aware = False
        if not aware:
            raise SpecError("exclude_newer must be a timestamp with a time zone")
    install = dependent.get("install", "editable")
    if install not in ("editable", "regular"):
        raise SpecError("dependent.install must be editable or regular")
    ignore_limits = dependent.get("ignore_limits", False)
    if not isinstance(ignore_limits, bool):
        raise SpecError("dependent.ignore_limits must be true or false")
    folder = dependent.get("folder")
    if folder is not None and not (isinstance(folder, str) and re.fullmatch(r"[\w.-]+(/[\w.-]+)*", folder, re.ASCII)
                                   and ".." not in folder.split("/")):
        raise SpecError("dependent.folder must be a folder inside the source, like packages/name")
    command = _strings(dependent, "test_command") or ["python", "-m", "pytest"]
    env = dependent.get("env", {})
    if not isinstance(env, dict) or not all(
            isinstance(v, str) and re.fullmatch(r"[A-Za-z_]\w*", k, re.ASCII) for k, v in env.items()):
        raise SpecError("dependent.env must map names to strings")
    limits = _take(data.get("limits", {}), "limits", [], Limits.__dataclass_fields__)
    if not all(type(v) in (int, float) and 0 < v < math.inf for v in limits.values()):
        raise SpecError("limits must be positive numbers")
    return Spec(
        library=library["name"],
        old=_version(library["old"], base, "library.old"),
        new=_version(library["new"], base, "library.new"),
        dependent=dependent["name"],
        source=_source(dependent["source"], base),
        folder=folder,
        python=python,
        exclude_newer=cutoff,
        extras=_strings(dependent, "extras"),
        groups=_strings(dependent, "groups"),
        requirements_files=_strings(dependent, "requirements_files"),
        extra_requirements=_strings(dependent, "extra_requirements"),
        install=install,
        ignore_limits=ignore_limits,
        test_command=command,
        env=env,
        limits=Limits(**limits),
    )


def dump_spec(spec):
    """The JSON form of a spec, for parse_spec. Its paths are absolute."""
    fields = {key: value for key, value in spec.to_dict().items() if value is not None}
    top = {key: fields.pop(key) for key in ("python", "exclude_newer", "limits") if key in fields}
    library = {"name": fields.pop("library"), "old": fields.pop("old"), "new": fields.pop("new")}
    return {"library": library, "dependent": {"name": fields.pop("dependent"), **fields}, **top}


def load_spec(path):
    path = Path(path)
    try:
        data = json.loads(path.read_text())
    except OSError as exc:
        raise SpecError(f"could not read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise SpecError(f"{path} is not valid JSON: {exc}") from exc
    return parse_spec(data, path.resolve().parent)
