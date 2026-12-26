"""Docker plumbing and the isolation rules every container gets."""
import hashlib
import os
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


def build_image(python):
    """Build the sandbox image for one Python version, unless it exists already."""
    container = resources.files("blast_radius") / "container"
    files = {f.name: f.read_bytes() for f in container.iterdir() if f.is_file()}
    digest = hashlib.sha256(UV_VERSION.encode())
    for name in sorted(files):
        digest.update(name.encode() + files[name])
    tag = f"blast-radius-sandbox:py{python}-{digest.hexdigest()[:12]}"
    if not docker("image", "ls", "-q", tag):
        with tempfile.TemporaryDirectory() as context:
            for name, data in files.items():
                Path(context, name).write_bytes(data)
            fetch_uv(Path(context, "uv"))
            docker("build", "-q", "--network", "none", "--build-arg", f"PYTHON_VERSION={python}",
                   "-t", tag, context)
    return tag


@dataclass
class Finished:
    status: str  # completed, timeout, killed, disk_limit
    exit_code: int | None
    seconds: float
    log: bytes
    files: dict


class Session:
    """One comparison's containers, volumes and network, all removed at the end."""

    def __init__(self, image, limits, input_dir, ca_bundle=None):
        self.image = image
        self.limits = limits
        self.input_dir = Path(input_dir)
        self.ca_bundle = ca_bundle
        self.id = uuid.uuid4().hex[:12]
        self.label = f"{LABEL}={self.id}"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for container in docker("ps", "-aq", "--filter", f"label={self.label}", check=False).split():
            docker("rm", "-f", "-v", container, check=False)
        for volume in docker("volume", "ls", "-q", "--filter", f"label={self.label}", check=False).split():
            docker("volume", "rm", "-f", volume, check=False)
        for network in docker("network", "ls", "-q", "--filter", f"label={self.label}", check=False).split():
            docker("network", "rm", network, check=False)

    def volume(self, name):
        full = f"br-{self.id}-{name}"
        docker("volume", "create", "--label", self.label, full)
        return full

    def _create(self, name, command, *, network, env, mounts, limits, extra=()):
        args = [
            "create", "--name", f"br-{self.id}-{name}", "--label", self.label,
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
        docker("network", "create", "--internal", "--label", self.label,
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
        container = self._create("mirror", command, network="bridge", env={}, mounts=mounts,
                                 limits=self.limits, extra=hosts)
        docker("network", "connect", network, container)
        docker("start", container)
        for _ in range(60):
            if "ready" in docker("logs", container):
                break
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

    def run(self, name, command, *, seconds, network="none", env=None, mounts=(), outputs=()):
        """Run untrusted code to completion, a limit, or a timeout."""
        out = self.volume(f"{name}-out")
        container = self._create(
            name, command, network=network, env=env or {}, limits=self.limits,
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
            files = read_output_files(copy.stdout, set(outputs))
            copy.kill()
        docker("rm", "-f", container)
        docker("volume", "rm", "-f", out)
        return Finished(status, int(exit_code) if status == "completed" else None,
                        round(elapsed, 2), log, files)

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
