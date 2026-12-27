"""Docker plumbing and the isolation rules every container gets."""
import fcntl
import hashlib
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from .results import read_output_files
from .sources import UV_VERSION, fetch_uv

RUNTIME = "runsc"
LABEL = "blast-radius"
# The process that will clean up, and where it runs, so that `clean` can tell when it is gone.
OWNER = "blast-radius.pid"
HOST = "blast-radius.host"
# On volumes that can outlive a run: the directory with the records of those that were saved.
INSTALLED = "blast-radius.installed"
WORK_DIRECTORY = re.compile(r"blast-radius-run-([0-9]{1,9})-[a-z0-9_]{8}")
# How long a container may outlive its limit if the process watching it is killed.
GRACE_SECONDS = 60
# Docker copies proxy settings from the user's client config into containers
# unless they are set explicitly. Those can hold credentials.
NO_PROXY_ENV = {name: "" for upper in ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY")
                for name in (upper, upper.lower())}


class SandboxError(RuntimeError):
    pass


def docker(*args, check=True):
    try:
        proc = subprocess.run(["docker", *args], capture_output=True, text=True, errors="replace")
    except FileNotFoundError:
        raise SandboxError("docker is not installed") from None
    if check and proc.returncode != 0:
        raise SandboxError(f"docker {args[0]} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def require_gvisor():
    """Refuse to run strangers' code with only the host kernel in the way."""
    if RUNTIME not in docker("info", "-f", "{{range $k, $v := .Runtimes}}{{$k}} {{end}}").split():
        raise SandboxError(
            "gVisor is not set up as a Docker runtime, so untrusted code would not be isolated. "
            "Install it: https://gvisor.dev/docs/user_guide/install/")
    major = int(docker("version", "-f", "{{.Server.Version}}").split(".")[0])
    if major < 28:
        raise SandboxError("Docker 28 or newer is needed for networks the host is not attached to")


@contextmanager
def one_at_a_time(what):
    """Hold a lock that this user's other processes on this machine respect."""
    path = Path(tempfile.gettempdir(), f"blast-radius-{os.getuid()}-{what}.lock")
    with open(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def build_image(python):
    """Build the sandbox image for one Python version, unless it exists already."""
    container = resources.files("blast_radius") / "container"
    files = {f.name: f.read_bytes() for f in container.iterdir() if f.is_file()}
    digest = hashlib.sha256(UV_VERSION.encode())
    for name in sorted(files):
        digest.update(name.encode() + files[name])
    tag = f"blast-radius-sandbox:py{python}-{digest.hexdigest()[:12]}"
    if docker("image", "ls", "-q", tag):
        return tag
    with one_at_a_time("build"), tempfile.TemporaryDirectory() as context:
        if not docker("image", "ls", "-q", tag):  # another check may have built it while we waited
            for name, data in files.items():
                Path(context, name).write_bytes(data)
            fetch_uv(Path(context, "uv"))
            docker("build", "-q", "--network", "none", "--build-arg", f"PYTHON_VERSION={python}",
                   "-t", tag, context)
    return tag


def is_running(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # another user's process
    return True


def _remove(label):
    """Remove every container, volume and network with this label. Returns how many there were."""
    count = 0
    for listing, removal in ((("ps", "-aq"), ("rm", "-f", "-v")),
                             (("volume", "ls", "-q"), ("volume", "rm", "-f")),
                             (("network", "ls", "-q"), ("network", "rm"))):
        for item in docker(*listing, "--filter", f"label={label}", check=False).split():
            docker(*removal, item, check=False)
            count += 1
    return count


def remove_volume(name):
    """Returns False if a container, even one that is not running, still has this volume."""
    docker("volume", "rm", "-f", name, check=False)
    return not docker("volume", "ls", "-q", "--filter", f"name=^{name}$")


def abandoned_volumes(records):
    """Volumes for installed sides whose run is over. Those named in `records` were saved."""
    found = docker("volume", "ls", "--filter", f"label={INSTALLED}={records}",
                   "--format", f'{{{{.Name}}}} {{{{.Label "{OWNER}"}}}} {{{{.Label "{HOST}"}}}}')
    rows = [line.split(" ") for line in found.splitlines()]
    return [row[0] for row in rows if len(row) == 3 and row[1].isdigit()
            and row[2] == socket.gethostname() and not is_running(row[1])]


def work_directory():
    """A temporary directory named after this process, for the same reason as OWNER."""
    return tempfile.TemporaryDirectory(prefix=f"blast-radius-run-{os.getpid()}-")


def clean():
    """Remove what killed runs left behind. Returns how many things were removed.

    Anything whose owner we cannot check, such as a run in another container
    that shares this Docker, is left alone.
    """
    sessions = {}
    for listing in (("ps", "-a"), ("volume", "ls"), ("network", "ls")):
        found = docker(*listing, "--filter", f"label={LABEL}",
                       "--format", f'{{{{.Label "{LABEL}"}}}} {{{{.Label "{OWNER}"}}}} {{{{.Label "{HOST}"}}}}')
        for line in found.splitlines():
            fields = line.split(" ")
            if len(fields) == 3 and fields[1].isdigit() and fields[2] == socket.gethostname():
                sessions[fields[0]] = fields[1]
    count = sum(_remove(f"{LABEL}={session}") for session, owner in sessions.items() if not is_running(owner))
    for path in Path(tempfile.gettempdir()).glob("blast-radius-run-*"):
        ours = WORK_DIRECTORY.fullmatch(path.name)
        if ours and path.is_dir() and not path.is_symlink() and path.stat().st_uid == os.getuid() \
                and not is_running(ours[1]):
            shutil.rmtree(path, ignore_errors=True)
            count += 1
    return count


@dataclass
class Finished:
    status: str  # completed, timeout, killed, disk_limit
    exit_code: int | None
    seconds: float
    log: bytes
    files: dict
    skipped: list


class Session:
    """One comparison's containers, volumes and network, all removed at the end."""

    def __init__(self, image, limits, input_dir, ca_bundle=None):
        self.image = image
        self.limits = limits
        self.input_dir = Path(input_dir)
        self.ca_bundle = ca_bundle
        self.id = uuid.uuid4().hex[:12]
        self.label = f"{LABEL}={self.id}"
        owner = ["--label", f"{OWNER}={os.getpid()}", "--label", f"{HOST}={socket.gethostname()}"]
        self.labels = ["--label", self.label, *owner]
        self.owner = owner
        self.unsaved = set()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        _remove(self.label)
        for name in self.unsaved:
            remove_volume(name)

    def new_installed(self, records):
        """Two volumes to install one side in. They go when the session ends, unless keep_installed is called."""
        names = tuple(f"br-installed-{uuid.uuid4().hex}-{what}" for what in ("venv", "src"))
        self.unsaved.update(names)
        for name in names:
            docker("volume", "create", *self.owner, "--label", f"{INSTALLED}={records}", name)
        self._hold(names)
        return names

    def keep_installed(self, names):
        self.unsaved.difference_update(names)

    def reuse_installed(self, names):
        """Hold volumes that an earlier run saved. Returns False if they are gone."""
        holder = self._hold(names)
        # Docker makes an empty volume, without our label, in place of one that does not exist.
        made_up = [name for name in names if not docker(
            "volume", "inspect", "-f", f'{{{{index .Labels "{INSTALLED}"}}}}', name)]
        if made_up:
            docker("rm", "-f", holder)
            for name in made_up:
                remove_volume(name)
        return not made_up

    def _hold(self, names):
        """Keep other runs from removing these volumes, by having a container that is never started."""
        venv, src = names
        return docker("create", *self.labels, "--network", "none",
                      "--mount", f"type=volume,src={venv},dst=/venv",
                      "--mount", f"type=volume,src={src},dst=/work/src", self.image, "true")

    def volume(self, name):
        full = f"br-{self.id}-{name}"
        docker("volume", "create", *self.labels, full)
        return full

    def _create(self, name, command, *, seconds, network, env, mounts, limits, extra=()):
        # We stop the container at its limit. If we are killed first, it stops itself,
        # unless the code in it is out to prevent that. Then `clean` has to do it.
        command = ["timeout", "-k", "10", str(math.ceil(seconds) + GRACE_SECONDS), *command]
        args = [
            "create", "--name", f"br-{self.id}-{name}", *self.labels,
            "--runtime", RUNTIME, "--network", network, "--hostname", "sandbox",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", f"{limits.memory_mb}m", "--memory-swap", f"{limits.memory_mb}m",
            "--cpus", str(limits.cpus), "--pids-limit", str(limits.pids),
            "--log-driver", "json-file", "--log-opt", "max-size=16m", "--log-opt", "max-file=1",
        ]
        for key, value in {**NO_PROXY_ENV, **env}.items():
            args += ["--env", f"{key}={value}"]
        for mount in mounts:
            args += ["--mount", mount]
        return docker(*args, *extra, self.image, *command)

    @contextmanager
    def package_mirror(self):
        """A network whose only other member is a read-only PyPI mirror. Yields (network, url)."""
        network = f"br-{self.id}"
        # "isolated" keeps the host itself off this network.
        docker("network", "create", "--internal", *self.labels,
               "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated", network)
        command = ["python", "-I", "/opt/blast-radius/package_mirror.py"]
        mounts = []
        if self.ca_bundle:
            mounts = [f"type=bind,src={Path(self.ca_bundle).resolve()},dst=/ca.pem,readonly"]
            command.append("/ca.pem")
        # Docker's own DNS does not work under gVisor, so look the two hosts up here.
        hosts = []
        for host in ("pypi.org", "files.pythonhosted.org"):
            try:
                hosts += ["--add-host", f"{host}:{socket.gethostbyname(host)}"]
            except OSError as exc:
                raise SandboxError(f"could not look up {host}: {exc}") from exc
        container = self._create("mirror", command, seconds=2 * self.limits.prepare_seconds, network="bridge",
                                 env={}, mounts=mounts, limits=self.limits, extra=hosts)
        docker("network", "connect", network, container)
        docker("start", container)
        for _ in range(240):
            said = docker("logs", container)
            if "ready" in said:
                break
            if "certificate" in said:
                raise SandboxError(
                    "PyPI's certificate is not trusted inside the sandbox. This network probably inspects TLS: "
                    "set BLAST_RADIUS_CA_BUNDLE to the file with its CA certificate")
            if "unreachable" in said:
                raise SandboxError(f"the package mirror cannot reach PyPI: {said.splitlines()[-1]}")
            if docker("inspect", "-f", "{{.State.Status}}", container) == "exited":
                log = subprocess.run(["docker", "logs", container], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, errors="replace").stdout.strip()
                raise SandboxError(f"the package mirror stopped: {log.splitlines()[-1] if log else 'no output'}. "
                                   "If you set a CA file, every user must be able to read it")
            time.sleep(0.5)
        else:
            raise SandboxError("the package mirror did not start")
        address = docker("inspect", "-f", f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}',
                         container)
        try:
            yield network, f"http://{address}:8080"
        finally:
            docker("rm", "-f", container, check=False)
            docker("network", "rm", network, check=False)

    def run(self, name, command, *, seconds, network="none", env=None, mounts=(), outputs=(),
            folder=None):
        """Run untrusted code to completion, a limit, or a timeout.

        Files named in `outputs`, and any in `folder`, are read back from /out.
        """
        out = self.volume(f"{name}-out")
        container = self._create(
            name, command, seconds=seconds, network=network, env=env or {}, limits=self.limits,
            mounts=[*mounts, f"type=volume,src={out},dst=/out",
                    f"type=bind,src={self.input_dir},dst=/input,readonly"])
        started = time.monotonic()
        docker("start", container)
        status = self._wait(container, started + seconds)
        elapsed = time.monotonic() - started
        if status != "completed":
            docker("kill", container, check=False)
        docker("wait", container, check=False)
        exit_code, oom = docker("inspect", "-f", "{{.State.ExitCode}} {{.State.OOMKilled}}", container).split()
        if status == "completed" and (oom == "true" or exit_code == "137"):
            status = "killed"
        log = subprocess.run(["docker", "logs", container], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT).stdout
        copy = subprocess.Popen(["docker", "cp", f"{container}:/out", "-"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        with copy:
            files, skipped = read_output_files(copy.stdout, set(outputs), folder)
            copy.kill()
        docker("rm", "-f", container)
        docker("volume", "rm", "-f", out)
        return Finished(status, int(exit_code) if status == "completed" else None,
                        round(elapsed, 2), log, files, skipped)

    def _wait(self, container, deadline):
        waiter = subprocess.Popen(["docker", "wait", container],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            while True:
                try:
                    waiter.wait(timeout=2)
                    return "completed"
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() > deadline:
                    return "timeout"
                if free_disk_mb() < self.limits.min_free_disk_mb:
                    return "disk_limit"
        finally:
            waiter.kill()
            waiter.wait()


def free_disk_mb():
    """Free space where Docker keeps its data, or the nearest place we may look."""
    path = Path(docker("info", "-f", "{{.DockerRootDir}}"))
    while not os.access(path, os.X_OK):
        path = path.parent
    return shutil.disk_usage(path).free // (1024 * 1024)
