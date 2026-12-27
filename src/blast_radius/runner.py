"""Run one dependent's tests against two versions of one library.

This records what happened on each side. What it means is decided in labels.py;
the only thing asked of it here is whether another run is worth making.
"""
import hashlib
import json
import math
import re
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, labels, saved, sources
from .behavior import ScriptRun
from .results import count_outcomes, environment_changes, parse_freeze, parse_junit
from .sandbox import RUNTIME, SandboxError, Session, build_image, docker, require_gvisor, work_directory
from .spec import VERSION, SpecError

SCHEMA_VERSION = 1
SIDES = ("old", "new")
# The same on both sides, so that neither time zone nor hash order can differ.
FIXED_ENV = {"PYTHONHASHSEED": "0", "TZ": "UTC", "LANG": "C.UTF-8"}
RECHECK_PLUGIN = "blast_radius_recheck"
SCRIPT = "script.py"
VIEWABLE = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".svg", ".txt"}
MAX_PRINTED = 16 * 1024 * 1024  # by a script, per run
# What prepare.py can report. Installed code could have written that report, so nothing else is accepted.
PREPARED = {"ok", "source_failed", "resolve_conflict", "resolve_failed", "install_failed"}


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def test_argv(command, recheck=False):
    """Ask pytest for a machine-readable report; leave other commands alone.

    By default one test file that cannot be loaded stops pytest from running any
    of the others, which would hide everything else there is to compare.
    """
    if "pytest" in command:
        at = command.index("pytest") + 1
        ours = ["--junitxml=/out/junit.xml", "--continue-on-collection-errors"]
        if recheck:
            ours += ["-p", RECHECK_PLUGIN]
        return [*command[:at], *ours, *command[at:]]
    return list(command)


@dataclass
class Installed:
    """Both sides of a comparison, ready to run in."""
    out: Path
    result: dict
    session: Session
    volumes: dict  # one entry for each side that could be installed
    input_dir: Path


@contextmanager
def installed(spec, out_root, ca_bundle, progress, files=None, fresh=False, queued=None):
    """Install both sides, and save the result when the caller is done with them.

    `files` are extra inputs for the sandbox, by name. A side that an earlier run
    installed from the same inputs is used again, unless `fresh` is set.
    """
    require_gvisor()
    started = datetime.now(timezone.utc)
    run_id = f"{started:%Y%m%dT%H%M%SZ}-{normalize(spec.library)}-{normalize(spec.dependent)}-{uuid.uuid4().hex[:6]}"
    out = Path(out_root) / run_id
    out.mkdir(parents=True)
    result = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "started": started.isoformat(timespec="seconds"),
        "spec": spec.to_dict(),
        "step_seconds": {} if queued is None else {"queue": queued},  # what is done once for both sides
        "sides": {},
    }
    timer = time.monotonic()

    def lap(step):
        nonlocal timer
        now = time.monotonic()
        result["step_seconds"][step] = round(now - timer, 2)
        timer = now

    with work_directory() as tmp:
        # The sandbox's user must be able to read this. Its parent keeps other users of this machine out.
        input_dir = Path(tmp, "input")
        input_dir.mkdir()
        input_dir.chmod(0o755)
        progress("fetching source")
        for name, data in (files or {}).items():
            (input_dir / name).write_bytes(data)
        archive, archive_sha = sources.fetch_dependent(spec.source, input_dir)
        pins = {side: sources.library_requirement(spec.library, getattr(spec, side), input_dir / side)
                for side in SIDES}
        for path in input_dir.rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)
        cutoff = spec.exclude_newer or (
            sources.just_after_releases(spec.library, [spec.old, spec.new])
            if isinstance(spec.old, str) and isinstance(spec.new, str) else None)
        # Until the cutoff has passed, installing again could give something else.
        repeatable = cutoff is not None and datetime.fromisoformat(cutoff) < started and saved.most() > 0
        cutoff = cutoff or sources.now()
        lap("fetch")

        progress("building the sandbox image")
        image = build_image(spec.python)
        lap("image")
        result["inputs"] = {
            "exclude_newer": cutoff,
            "dependent_sha256": archive_sha,
            "library_sha256": {side: pins[side][1] for side in SIDES},
        }
        result["sandbox"] = {
            "image": docker("image", "inspect", "-f", "{{.Id}}", image),
            "runtime": RUNTIME,
            "uv": sources.UV_VERSION,
        }

        with Session(image, spec.limits, input_dir, ca_bundle) as session:
            volumes, locks, frozen, key = {}, {}, {}, None
            with ExitStack() as while_installing:
                network = None
                for side in SIDES:
                    if side == "new" and "old" not in frozen:
                        result["sides"]["new"] = {"prepare": {"status": "skipped"}, "runs": []}
                        break
                    job = {
                        "archive": archive,
                        "folder": spec.folder,
                        "library": spec.library,
                        "library_requirement": pins[side][0],
                        "extras": spec.extras, "groups": spec.groups,
                        "requirements_files": spec.requirements_files,
                        "extra_requirements": spec.extra_requirements,
                        "install": spec.install,
                        "ignore_limits": spec.ignore_limits,
                        "exclude_newer": cutoff,
                        "seed_lock": locks.get("old"),
                    }
                    looking = time.monotonic()
                    # Everything that can change what is installed. The new side is installed after the old
                    # one, with the same download cache, so what went into the old one counts for it too.
                    key = saved.key_for({
                        "version": __version__, "image": result["sandbox"]["image"], "job": job, "env": spec.env,
                        "dependent_sha256": archive_sha, "library_sha256": pins[side][1], "before": key})
                    if fresh:
                        saved.forget(key)
                    found = saved.find(key, session) if repeatable and not fresh else None
                    if found:
                        progress(f"{side}: using what an earlier run installed")
                        found.prepared = {**found.prepared, "seconds": round(time.monotonic() - looking, 2),
                                          "stage_seconds": {}, "cached": True}
                    else:
                        progress(f"{side}: installing")
                        if network is None:
                            saved.make_room(spec.limits.min_free_disk_mb)
                            cache = session.volume("cache")
                            timer = time.monotonic()
                            network, mirror = while_installing.enter_context(session.package_mirror())
                            lap("mirror")
                        (input_dir / "job.json").write_text(json.dumps(job))
                        (input_dir / "job.json").chmod(0o644)
                        places = session.new_installed(saved.directory())
                        found = saved.Side(places, *prepare(session, spec, side, places, cache, network, mirror))
                        if repeatable and found.prepared["status"] == "ok":
                            saved.keep(key, found, session)
                        found.prepared["cached"] = False
                    volumes[side] = found.volumes
                    for name, data in found.files.items():
                        save(out / side, "prepare.log" if name == "log" else name, data)
                    result["sides"][side] = {"prepare": found.prepared, "runs": []}
                    if found.prepared["status"] == "ok":
                        locks[side] = found.files["lock.txt"].decode(errors="replace")
                        frozen[side] = parse_freeze(found.files["freeze.txt"].decode(errors="replace"))

            if len(frozen) == 2:
                result["environment_changes"] = environment_changes(frozen["old"], frozen["new"])
            yield Installed(out, result, session, {side: volumes[side] for side in frozen}, input_dir)

    result["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    save(out, "result.json", json.dumps(result, indent=2).encode() + b"\n")


def compare(spec, out_root, repeats=1, ca_bundle=None, progress=lambda message: None, confirm=0,
            fresh=False, queued=None):
    """Test each side `repeats` times, then up to `confirm` times while they disagree.

    Only the tests that disagree are repeated. The whole suite is repeated when
    that cannot settle it, for example because a test fails only after others.
    """
    with installed(spec, out_root, ca_bundle, progress, fresh=fresh, queued=queued) as both:
        out, result, session, volumes, input_dir = both.out, both.result, both.session, both.volumes, both.input_dir
        # The old side is still worth testing when the new one cannot be
        # installed: it shows whether this dependent has a clean baseline.
        total = max(repeats, confirm)

        def verdict():
            return labels.label(result, labels.load_tests(out, result))

        def test_both(number, of, kind="runs"):
            for side in volumes:
                what = "testing" if kind == "runs" else "repeating the tests that disagree"
                progress(f"{side}: {what} ({number} of {of})")
                result["sides"][side].setdefault(kind, []).append(
                    run_tests(session, spec, side, number, volumes[side], out / side, kind))

        for number in range(1, repeats + 1):
            test_both(number, repeats)
        settled = False
        if total > repeats and "pytest" in spec.test_command and labels.needs_rerun(verdict()):
            names = labels.names_to_recheck(result, labels.load_tests(out, result))
            if names:
                result["rechecked"] = names
                (input_dir / "recheck.json").write_text(json.dumps(names))
                (input_dir / "recheck.json").chmod(0o644)
                for number in range(1, total - repeats + 1):
                    test_both(number, total - repeats, "rechecks")
                    if not labels.rechecks_usable(result, labels.load_tests(out, result)) \
                            or not labels.needs_rerun(verdict()):
                        break
                settled = labels.settled_by_rechecks(result, labels.load_tests(out, result))
        if not settled:
            for number in range(repeats + 1, total + 1):
                if not labels.needs_rerun(verdict()):
                    break
                test_both(number, total)
    return out, result


def compare_script(spec, script, out_root, repeats=5, ca_bundle=None, progress=lambda message: None,
                   fresh=False):
    """Run one Python script `repeats` times on each side. Returns (out, result, runs by side).

    This is for behavior that a project's own tests do not cover.
    """
    script = Path(script)
    if not script.is_file():
        raise SpecError(f"{script} is not a file")
    source = script.read_bytes()
    ran = {side: [] for side in SIDES}
    with installed(spec, out_root, ca_bundle, progress, {SCRIPT: source}, fresh) as both:
        save(both.out, SCRIPT, source)
        for number in range(1, repeats + 1):
            for side, volumes in both.volumes.items():
                progress(f"{side}: running the script ({number} of {repeats})")
                done = run_command(both.session, spec, f"{side}-script-{number}", ["python", f"/input/{SCRIPT}"], volumes, capture=True)
                where = both.out / side / "script" / str(number)
                printed = {}
                for name in ("stdout", "stderr"):
                    data = done.files.pop(name, None)
                    save(where, f"{name}.log", data or b"")
                    printed[name] = data if data is not None and len(data) <= MAX_PRINTED else None
                # Never under their own names: tools on the host run or obey files such as
                # conftest.py and CLAUDE.md wherever they find them.
                saved = {}
                for count, (name, data) in enumerate(sorted(done.files.items()), 1):
                    suffix = Path(name).suffix.lower()
                    saved[f"{count:03}{suffix if suffix in VIEWABLE else '.data'}"] = name.removeprefix("files/")
                    save(where / "files", list(saved)[-1], data)
                run = ScriptRun(done.status, done.exit_code, **printed, skipped=done.skipped, files={
                    name.removeprefix("files/"): hashlib.sha256(data).hexdigest() for name, data in done.files.items()})
                both.result["sides"][side].setdefault("script", []).append(
                    {"status": done.status, "exit_code": done.exit_code, "seconds": done.seconds,
                     "files": saved, "skipped_files": run.skipped})
                ran[side].append(run)
    return both.out, both.result, ran


def save(directory, name, data):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_bytes(data)


def read_prepared(data):
    report = json.loads(data)
    status, version = report["status"], report.get("library_version")
    if status not in PREPARED:
        raise ValueError("unknown status")
    if not (isinstance(version, str) and len(version) <= 100 and VERSION.fullmatch(version)):
        version = None
    seconds = {str(stage): float(taken) for stage, taken in report["stage_seconds"].items()}
    if not all(map(math.isfinite, seconds.values())):
        raise ValueError("not a time")
    return {"status": status, "library_version": version, "stage_seconds": seconds}


def prepare(session, spec, side, volumes, cache, network, mirror):
    venv, src = volumes
    done = session.run(
        f"{side}-prepare", ["python", "-I", "/opt/blast-radius/prepare.py"],
        seconds=spec.limits.prepare_seconds, network=network,
        env={**FIXED_ENV, **spec.env,
             "UV_DEFAULT_INDEX": f"{mirror}/simple/", "PIP_INDEX_URL": f"{mirror}/simple/",
             "PIP_TRUSTED_HOST": mirror.split("//")[1], "UV_CACHE_DIR": "/cache",
             "UV_PYTHON_DOWNLOADS": "never", "UV_NO_PROGRESS": "1"},
        mounts=[f"type=volume,src={venv},dst=/venv", f"type=volume,src={src},dst=/work/src",
                f"type=volume,src={cache},dst=/cache"],
        outputs=["prepare.json", "lock.txt", "freeze.txt"])
    files = {"log": done.log, **done.files}
    prepared = {"status": done.status, "seconds": done.seconds}
    if done.status == "completed":
        try:
            prepared.update(read_prepared(files.pop("prepare.json")))
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            prepared["status"] = "install_failed"
    files.pop("prepare.json", None)
    if prepared["status"] == "ok" and not {"lock.txt", "freeze.txt"} <= files.keys():
        prepared["status"] = "install_failed"
    return prepared, files


def run_command(session, spec, name, command, volumes, recheck=False, capture=False):
    """Run a command in one side's environment, on a fresh copy of the source and with no network."""
    venv, src = volumes
    env = {**FIXED_ENV, **spec.env, "PATH": "/venv/bin:/usr/local/bin:/usr/bin:/bin", "VIRTUAL_ENV": "/venv"}
    if recheck:
        env["PYTHONPATH"] = ":".join(filter(None, [env.get("PYTHONPATH"), "/opt/blast-radius/plugin"]))
    done = session.run(
        name, ["/usr/local/bin/python", "-I", "/opt/blast-radius/run_tests.py",
               *(["--capture"] if capture else []), *command],
        seconds=spec.limits.test_seconds,
        env=env,
        mounts=[f"type=volume,src={venv},dst=/venv,readonly", f"type=volume,src={src},dst=/template,readonly"],
        outputs=["stdout", "stderr"] if capture else ["junit.xml"], folder="files" if capture else None)
    if done.exit_code == 97 and not done.files:
        raise SandboxError("could not copy the prepared source into the test sandbox")
    return done


def run_tests(session, spec, side, number, volumes, out, kind="runs"):
    """Run the whole suite, or for kind "rechecks" only the tests named in recheck.json."""
    recheck = kind == "rechecks"
    done = run_command(session, spec, f"{side}-{'recheck' if recheck else 'test'}-{number}",
                       test_argv(spec.test_command, recheck), volumes, recheck)
    where = out / kind / str(number)
    save(where, "output.log", done.log)
    run = {"status": done.status, "exit_code": done.exit_code, "seconds": done.seconds, "counts": None}
    if done.exit_code == 98 and done.files:  # finished, but never exited by itself
        run["exit_code"], run["lingered"] = None, True
    if "junit.xml" in done.files:
        save(where, "junit.xml", done.files["junit.xml"])
        tests = parse_junit(done.files["junit.xml"])
        if tests is not None:
            save(where, "tests.json", json.dumps(tests, indent=1).encode() + b"\n")
            run["counts"] = count_outcomes(tests)
    if run["status"] == "completed" and run["counts"] is None:
        run["status"] = "no_report"
    return run
