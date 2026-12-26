"""Runs inside the sandbox: unpack the dependent, resolve, install.

Must stay compatible with every Python version we test on (3.8+).
"""
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import zipfile

SRC = "/work/src"
OUT = "/out"
LOCK = OUT + "/lock.txt"


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_name(line):
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
    return normalize(match.group(1)) if match else ""


class StageFailed(Exception):
    def __init__(self, status):
        self.status = status


def run(status, cmd):
    print("+ " + " ".join(cmd), flush=True)
    proc = subprocess.Popen(
        cmd, cwd=SRC, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        universal_newlines=True, errors="replace",
    )
    tail = []
    for line in proc.stdout:
        sys.stdout.write(line)
        tail = tail[-400:] + [line]
    sys.stdout.flush()
    if proc.wait() != 0:
        said = "".join(tail)
        # A build that fails can print anything, including the resolver's words.
        if status == "resolve_failed" and "No solution found" in said and "ailed to build" not in said:
            status = "resolve_conflict"
        raise StageFailed(status)


def unpack(archive, folder):
    if archive.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            z.extractall("/work/unpacked")
    else:
        with tarfile.open(archive) as t:
            t.extractall("/work/unpacked", filter="data")
    entries = os.listdir("/work/unpacked")
    root = "/work/unpacked"
    if len(entries) == 1 and os.path.isdir(os.path.join(root, entries[0])):
        root = os.path.join(root, entries[0])
    root = os.path.join(root, folder)
    subprocess.check_call(["cp", "-a", root + "/.", SRC + "/"])


def main():
    with open("/input/job.json") as f:
        job = json.load(f)
    result = {"status": "ok", "stage_seconds": {}}
    started = time.time()

    def lap(stage):
        nonlocal started
        now = time.time()
        result["stage_seconds"][stage] = round(now - started, 2)
        started = now

    try:
        try:
            unpack("/input/" + job["archive"], job.get("folder") or "")
        except Exception as exc:
            print("could not unpack source: %r" % exc, flush=True)
            raise StageFailed("source_failed")
        lap("unpack")

        lines = [job["library_requirement"]]
        project = SRC + ("[" + ",".join(job["extras"]) + "]" if job["extras"] else "")
        lines.append("-e " + project if job["install"] == "editable" else project)
        lines += ["-r " + os.path.join(SRC, f) for f in job["requirements_files"]]
        lines += job["extra_requirements"]
        with open("/work/requirements.in", "w") as f:
            f.write("\n".join(lines) + "\n")

        # uv keeps the versions already in the output file whenever it can, so
        # seeding it with the old side's lock holds everything else still.
        if job.get("seed_lock"):
            library = normalize(job["library"])
            with open(LOCK, "w") as f:
                for line in job["seed_lock"].splitlines():
                    if requirement_name(line) != library:
                        f.write(line + "\n")

        common = ["--exclude-newer", job["exclude_newer"]]
        compile_cmd = ["uv", "pip", "compile", "/work/requirements.in", "-o", LOCK,
                       "--no-header", "--no-annotate", "--python", sys.executable]
        if job.get("ignore_limits"):
            # The versions we ask for replace what anything else says about this library.
            with open("/work/overrides.in", "w") as f:
                f.write(job["library_requirement"] + "\n")
            compile_cmd += ["--overrides", "/work/overrides.in"]
        for group in job["groups"]:
            compile_cmd += ["--group", SRC + "/pyproject.toml:" + group]
        run("resolve_failed", compile_cmd + common)
        lap("resolve")

        run("install_failed", ["uv", "venv", "--clear", "--python", sys.executable, "/venv"])
        run("install_failed", ["uv", "pip", "sync", LOCK, "--python", "/venv/bin/python",
                               "--compile-bytecode", "--link-mode", "copy"] + common)
        with open(OUT + "/freeze.txt", "w") as f:
            subprocess.check_call(
                ["uv", "pip", "freeze", "--python", "/venv/bin/python"], stdout=f)
        version = subprocess.check_output(
            ["/venv/bin/python", "-I", "-c",
             "import sys, importlib.metadata as m; print(m.version(sys.argv[1]))",
             job["library"]], universal_newlines=True)
        # Installed packages can print too, as Python starts.
        result["library_version"] = version.strip().split("\n")[-1]
        lap("install")
    except StageFailed as exc:
        result["status"] = exc.status
    except subprocess.CalledProcessError as exc:
        print("failed: %r" % exc, flush=True)
        result["status"] = "install_failed"
    with open(OUT + "/prepare.json", "w") as f:
        json.dump(result, f)


main()
