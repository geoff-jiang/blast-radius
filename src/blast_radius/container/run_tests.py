"""Runs inside the sandbox: run the test command on a fresh copy of the source.

Some test suites finish and write their report, but a leftover thread or
process keeps pytest from exiting. Give those a little time, then stop.

With --capture, what the command prints is saved apart from its errors, and it
can leave files in /out/files.
"""
import os
import subprocess
import sys
import time

REPORT = "/out/junit.xml"
LINGER_SECONDS = 30
COPY_FAILED, LINGERED = 97, 98  # known to runner.py


def report_is_complete():
    try:
        with open(REPORT, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 64))
            return f.read().rstrip().endswith(b"</testsuites>")
    except OSError:
        return False


def main():
    if subprocess.call(["cp", "-a", "/template/.", "/work/src/"]) != 0:
        return COPY_FAILED
    command, streams = sys.argv[1:], {}
    if command[0] == "--capture":
        del command[0]
        os.mkdir("/out/files")
        streams = {name: open("/out/" + name, "wb") for name in ("stdout", "stderr")}
    tests = subprocess.Popen(command, cwd="/work/src", **streams)
    finished = None
    while True:
        try:
            code = tests.wait(timeout=1)
            return code if code >= 0 else 128 - code
        except subprocess.TimeoutExpired:
            pass
        if finished is None and report_is_complete():
            finished = time.monotonic()
        if finished is not None and time.monotonic() - finished > LINGER_SECONDS:
            print("blast-radius: the tests finished but did not exit; stopped them", flush=True)
            return LINGERED


if __name__ == "__main__":
    sys.exit(main())
