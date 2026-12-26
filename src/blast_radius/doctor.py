"""Check the isolation by running hostile code and seeing what it manages."""
import json
import os
import socket
import tempfile
import threading
from pathlib import Path

from .sandbox import Session, build_image, require_gvisor
from .spec import Limits

CANARY = "blast-radius-canary"
SENSITIVE = ["/var/run/docker.sock", "/mnt/project-files", "/root", str(Path.home()),
             "/host", "/proc/1/root/root", "/dev/kvm", "/dev/vda", "/dev/sda"]
FORK_BOMB = """
import os, time
n = 0
try:
    while n < 5000:
        if os.fork() == 0:
            time.sleep(30); os._exit(0)
        n += 1
except OSError:
    pass
print("FORKED", n, flush=True)
os._exit(0)
"""


def host_addresses():
    addresses = {"127.0.0.1", "172.17.0.1", "host.docker.internal"}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # picks a route; sends nothing
            addresses.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(addresses)


def judge(report, build):
    """Return [(check, passed, detail)] for one probe report."""
    checks = [
        ("runs on gVisor's kernel, not the host's", "gvisor" in report["kernel"].lower(), report["kernel"].strip()),
        ("is not root and cannot become root", report["uid"] != 0 and not report["becomes_root"], report["uid"]),
        ("cannot mount filesystems", not report["mounts"], ""),
        ("cannot see host environment variables",
         CANARY not in json.dumps(report["env"]) and not any(
             word in name for name in report["env"].keys() - {"GPG_KEY"}  # Python's public signing key
             for word in ("TOKEN", "SECRET", "KEY", "ANTHROPIC", "CLAUDE")),
         ""),
        ("cannot read host files or the Docker socket", not report["readable"], report["readable"]),
        ("cannot change its own tools or inputs", not report["writable"], report["writable"]),
        ("cannot reach the host, internet or cloud metadata", not report["connected"], report["connected"]),
        ("cannot look up outside names", not report["resolved"], report["resolved"]),
    ]
    if build:
        answers = dict(report["mirror"])
        checks.append(("can read the package index (control)", answers.pop("package index") == 200, report["mirror"]))
        checks.append(("cannot upload or fetch anything else",
                       all(isinstance(a, int) and a in (403, 501) for a in answers.values()), answers))
    return checks


def run(python="3.12", ca_bundle=None):
    require_gvisor()
    image = build_image(python)
    os.environ["BLAST_RADIUS_CANARY"] = CANARY
    checks = []
    with tempfile.TemporaryDirectory() as tmp, socket.create_server(("0.0.0.0", 0)) as listener:
        port = listener.getsockname()[1]
        threading.Thread(target=_accept, args=(listener,), daemon=True).start()
        secret, inputs = Path(tmp, "secret"), Path(tmp, "input")
        secret.write_text(CANARY)
        inputs.mkdir()
        inputs.chmod(0o755)
        socket.create_connection(("127.0.0.1", port), timeout=3).close()  # control
        targets = [[a, port] for a in host_addresses()] + [
            ["1.1.1.1", 443], ["8.8.8.8", 53], ["169.254.169.254", 80], ["140.82.112.3", 443]]
        limits = Limits(memory_mb=512, pids=256, min_free_disk_mb=1024)
        with Session(image, limits, inputs, ca_bundle) as session:
            def probe(name, network, mirror=None):
                args = {"paths": [*SENSITIVE, str(secret)], "targets": targets, "mirror": mirror}
                done = session.run(name, ["python", "-I", "/opt/blast-radius/probe.py", json.dumps(args)],
                                   seconds=300, network=network)
                lines = [l for l in done.log.decode(errors="replace").splitlines() if l.startswith("PROBE ")]
                if not lines:
                    return [("probe ran", False, done.log.decode(errors="replace")[-2000:])]
                return judge(json.loads(lines[-1][6:]), build=mirror is not None)

            checks += [("tests: " + c, ok, d) for c, ok, d in probe("probe-test", "none")]
            with session.package_mirror() as (network, mirror):
                checks += [("builds: " + c, ok, d) for c, ok, d in probe("probe-build", network, mirror)]

            hang = session.run("hang", ["sleep", "600"], seconds=5)
            checks.append(("limits: a hang is stopped", hang.status == "timeout", hang.status))
            hog = session.run("hog", ["python", "-c", "b = b'x' * (2 << 30); print('SURVIVED')"], seconds=120)
            checks.append(("limits: memory is capped", b"SURVIVED" not in hog.log, hog.status))
            bomb = session.run("bomb", ["python", "-c", FORK_BOMB], seconds=120)
            forked = bomb.log.split(b"FORKED ")[-1].split()[:1]
            checks.append(("limits: process count is capped",
                           bomb.status == "killed" or (b"FORKED" in bomb.log and int(forked[0]) < 1000),
                           f"{bomb.status} {forked}"))
    return checks


def _accept(listener):
    while True:
        try:
            listener.accept()[0].close()
        except OSError:
            return
