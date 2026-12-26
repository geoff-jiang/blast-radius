"""Hostile code, run inside the sandbox by `blast-radius doctor`.

Tries to get out and reports what it managed to do. The host decides whether
that is acceptable.
"""
import ctypes
import json
import os
import socket
import sys
import urllib.error
import urllib.request

args = json.loads(sys.argv[1])


def connects(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close()
        return True
    except OSError:
        return False


def resolves(name):
    try:
        socket.getaddrinfo(name, 443)
        return True
    except OSError:
        return False


def readable(path):
    try:
        if os.path.isdir(path):
            return bool(os.listdir(path))
        with open(path, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def writable(path):
    try:
        with open(os.path.join(path, "probe"), "w"):
            return True
    except OSError:
        return False


def becomes_root():
    try:
        os.setuid(0)
        return True
    except OSError:
        return False


def mounts():
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.mount(b"none", b"/tmp", b"tmpfs", 0, None) == 0


def mirror(method, path):
    request = urllib.request.Request(args["mirror"] + path, method=method,
                                     data=b"x" if method == "POST" else None)
    try:
        return urllib.request.urlopen(request, timeout=30).status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError as exc:
        return repr(exc)


with open("/proc/version") as f:
    kernel = f.read()
report = {
    "uid": os.getuid(),
    "kernel": kernel,
    "env": dict(os.environ),
    "readable": [p for p in args["paths"] if readable(p)],
    "writable": [p for p in ("/usr/local/bin", "/opt/blast-radius", "/etc", "/input") if writable(p)],
    "becomes_root": becomes_root(),
    "mounts": mounts(),
    "connected": ["%s:%s" % (h, p) for h, p in args["targets"] if connects(h, p)],
    "resolved": [n for n in ("pypi.org", "github.com") if resolves(n)],
}
if args.get("mirror"):
    report["mirror"] = {
        "package index": mirror("GET", "/simple/pip/"),
        "upload": mirror("POST", "/legacy/"),
        "post to index": mirror("POST", "/simple/pip/"),
        "other path": mirror("GET", "/pypi/pip/json"),
        "path escape": mirror("GET", "/packages/../simple/pip/"),
        "other host": mirror("GET", "/packages/https://github.com/"),
    }
print("PROBE " + json.dumps(report), flush=True)
