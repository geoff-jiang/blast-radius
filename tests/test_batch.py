import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from blast_radius import batch, redis_queue
from blast_radius.cli import main
from blast_radius.redis_queue import QueueError, RedisQueue
from blast_radius.spec import Limits, dump_spec, load_spec, parse_spec

EXAMPLES = Path(__file__).parent.parent / "examples"


def some_jobs(count, source=None):
    data = {"library": {"name": "lib", "old": "1", "new": "2"}}
    return batch.make_jobs(
        [parse_spec({**data, "dependent": {"name": f"dep-{n}", "source": source or {"pypi": "dep", "version": "1"}}})
         for n in range(count)], repeats=1, confirm=5)


def passed(**more):
    return {"worker": "here", "label": "unaffected", "seconds": 1, "summary": "fine", **more}


@pytest.mark.parametrize("path", [EXAMPLES / "flask-login-werkzeug.json", EXAMPLES / "toy" / "capped.json"])
def test_spec_survives_the_queue(path):
    spec = load_spec(path)
    assert parse_spec(json.loads(json.dumps(dump_spec(spec)))) == spec


def test_every_field_survives_the_queue():
    spec = parse_spec({
        "library": {"name": "lib", "old": "1", "new": "2"}, "python": "3.11", "exclude_newer": "2025-01-01T00:00:00Z",
        "dependent": {"name": "dep", "source": {"github": "a/b", "commit": "0" * 40}, "folder": "packages/dep",
                      "extras": ["a"], "groups": ["b"], "requirements_files": ["c"], "extra_requirements": ["d"],
                      "install": "regular", "ignore_limits": True, "test_command": ["true"], "env": {"A": "b"}},
        "limits": {"cpus": 1}})
    assert parse_spec(dump_spec(spec)) == spec


def test_as_many_checks_as_fit(monkeypatch):
    monkeypatch.setattr("os.sched_getaffinity", lambda pid: set(range(16)), raising=False)
    monkeypatch.setattr("os.sysconf", {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": 32 * 1024 * 256}.get)
    assert batch.capacity([Limits(cpus=2, memory_mb=4096)]) == 8
    assert batch.capacity([Limits(cpus=2, memory_mb=4096), Limits(cpus=1, memory_mb=16384)]) == 2
    assert batch.capacity([Limits(cpus=64)]) == 1


def test_checks_run_at_the_same_time_and_each_runs_once(monkeypatch, tmp_path):
    together = threading.Barrier(3, timeout=10)  # breaks unless three run at once
    seen = []

    def check(job, out, ca_bundle, keep_going):
        seen.append(job["id"])
        together.wait()
        return passed()

    monkeypatch.setattr(batch, "check", check)
    told = []
    results = batch.run_local(some_jobs(9), 3, tmp_path, done=lambda job, result: told.append(job["id"]))
    assert sorted(seen) == sorted(told) == sorted(results) == [f"{n:04}" for n in range(1, 10)]


def child(monkeypatch, code):
    """Replace the command that a check runs."""
    monkeypatch.setattr(batch, "START", code)


def test_one_broken_check_does_not_stop_the_others(monkeypatch, tmp_path):
    child(monkeypatch, """
import json, os, sys
name = json.load(open(sys.argv[3 if sys.argv[2] == "run" else 5]))["dependent"]["name"]
if name == "dep-0": os.kill(os.getpid(), 9)
if name == "dep-1": sys.exit("error: could not fetch it")
if name == "dep-2": print("- fetching"); print("error: no such\\x1b[31m file", file=sys.stderr); sys.exit(2)
print(json.dumps({"results": "x", "verdict": {"label": "broke", "reason": "r", "summary": "s", "tests": {}}}))
""")
    jobs = some_jobs(4)
    results = batch.run_local(jobs, 2, tmp_path)
    assert results["0001"]["error"] == "the check stopped unexpectedly (exit code -9)"
    assert "exit code 1" in results["0002"]["error"]
    assert results["0003"]["error"].startswith("no such") and "\x1b" not in results["0003"]["error"]
    assert (results["0004"]["label"], results["0004"]["results"]) == ("broke", "x")
    summary = batch.summarize(jobs, results, batch.datetime.now(batch.timezone.utc), 7200, 2)
    assert (summary["finished"], summary["projects_per_hour"]) == (1, 0.5)
    assert summary["labels"] == {"error": 3, "broke": 1}


def test_check_gets_its_wait_its_flags_and_the_telemetry_address(monkeypatch, tmp_path):
    child(monkeypatch, """
import json, os, sys
said = [sys.argv[sys.argv.index("--queued") + 1], "--fresh" in sys.argv, os.environ["BLAST_RADIUS_TELEMETRY"]]
print("- could not send timings to the --telemetry address: refused", file=sys.stderr)
print(json.dumps({"results": "x", "verdict": {"label": "broke", "reason": "r", "summary": said}}))
""")
    monkeypatch.setenv("BLAST_RADIUS_TELEMETRY", "http://here:4318")
    job = {**some_jobs(1)[0], "fresh": True}
    told = []
    taken = batch.Taken(job, waited=12.5)
    queue = batch.LocalQueue([])
    batch.Pool(queue, 1, tmp_path, progress=told.append)._check(taken)
    assert queue.results["0001"]["summary"] == ["12.5", True, "http://here:4318"]
    assert any("could not send timings" in line for line in told)


def test_stopping_ends_the_checks_that_are_running(monkeypatch, tmp_path):
    child(monkeypatch, f"""
import pathlib, signal, sys, time
def stop(*args):
    pathlib.Path({str(tmp_path / 'cleaned')!r}).touch(); sys.exit(1)
signal.signal(signal.SIGTERM, stop)
pathlib.Path({str(tmp_path / 'running')!r}).touch()
time.sleep(60)
""")
    queue = batch.LocalQueue(some_jobs(2))
    with batch.Pool(queue, 1, tmp_path):
        while not (tmp_path / "running").exists():
            time.sleep(0.05)
    assert (tmp_path / "cleaned").exists()
    assert len(queue.waiting) == 2 and not queue.results


def test_batch_needs_a_worker_count_that_makes_sense(capsys):
    with pytest.raises(SystemExit):
        main(["batch", str(EXAMPLES / "toy" / "breaks.json"), "--workers", "0"])


def test_redis_address_is_asked_for_and_never_shown(monkeypatch, capsys):
    pytest.importorskip("redis")
    spec = str(EXAMPLES / "toy" / "breaks.json")
    monkeypatch.delenv("BLAST_RADIUS_REDIS_URL", raising=False)
    assert main(["batch", spec, "--redis"]) == 2
    assert "BLAST_RADIUS_REDIS_URL" in capsys.readouterr().err
    monkeypatch.setenv("BLAST_RADIUS_REDIS_URL", "redis://:hunter2@127.0.0.1:1/0")
    assert main(["batch", spec, "--redis"]) == 2
    error = capsys.readouterr().err
    assert "could not connect" in error and "hunter2" not in error


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    pytest.importorskip("redis")
    if not shutil.which("redis-server"):
        pytest.skip("redis-server is not installed")
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    process = subprocess.Popen(["redis-server", "--port", str(port), "--save", "", "--bind", "127.0.0.1"],
                               cwd=tmp_path_factory.mktemp("redis"), stdout=subprocess.DEVNULL)
    url = f"redis://127.0.0.1:{port}/0"
    for _ in range(100):
        try:
            redis_queue.connect(url)
            break
        except QueueError:
            time.sleep(0.1)
    yield url
    process.terminate()
    process.wait()


@pytest.fixture
def client(server, monkeypatch):
    monkeypatch.setattr(redis_queue, "WAIT_MS", 50)
    client = redis_queue.connect(server)
    client.flushall()
    return client


def take(queue, slot=0):
    """The next check, past any that the queue drops."""
    for _ in range(10):
        taken = queue.take(slot)
        if taken.job:
            return taken
    return None


def test_workers_share_a_batch(client, monkeypatch, tmp_path):
    ran = []

    def check(job, out, ca_bundle, keep_going):
        ran.append((job["id"], out))
        time.sleep(0.05)
        return passed(worker=str(out))

    monkeypatch.setattr(batch, "check", check)
    jobs = some_jobs(12)
    told = []
    with batch.Pool(RedisQueue(client), 2, "a"), batch.Pool(RedisQueue(client), 2, "b"):
        results = batch.run_shared(RedisQueue(client), jobs, done=lambda job, result: told.append(job["id"]))
    assert len(ran) == len(told) == len(results) == 12
    assert {out for _, out in ran} == {"a", "b"}
    assert all(result["waited_seconds"] >= 0 for result in results.values())
    assert client.xlen(redis_queue.JOBS) == 0


def test_check_of_a_dead_worker_is_taken_over(client, monkeypatch):
    dead, alive = RedisQueue(client), RedisQueue(client)
    number = dead.submit(some_jobs(1))
    lost = take(dead)
    assert take(alive) is None  # not while it is being renewed
    monkeypatch.setattr(redis_queue, "LEASE_SECONDS", 0.05)
    time.sleep(0.1)
    taken = take(alive)
    assert taken.job == lost.job
    assert alive.renew(taken) and not dead.renew(lost)
    alive.finish(taken, passed(worker="alive"))
    dead.finish(lost, passed(worker="dead"))  # it was only slow, and comes second
    assert alive.collect(number, ())["0001"]["worker"] == "alive"
    assert client.xlen(redis_queue.JOBS) == 0


def test_renewing_keeps_others_away(client, monkeypatch):
    monkeypatch.setattr(redis_queue, "LEASE_SECONDS", 0.5)
    busy, idle = RedisQueue(client), RedisQueue(client)
    busy.submit(some_jobs(1))
    taken = take(busy)
    for _ in range(5):
        time.sleep(0.2)
        assert busy.renew(taken)
        assert not idle.take(0).job
    assert client.xpending_range(redis_queue.JOBS, redis_queue.GROUP, "-", "+", 1)[0]["times_delivered"] == 1


def test_check_that_kills_workers_is_given_up(client, monkeypatch):
    monkeypatch.setattr(redis_queue, "LEASE_SECONDS", 0.02)
    queue = RedisQueue(client)
    number = queue.submit(some_jobs(1))
    for _ in range(redis_queue.MAX_TRIES):
        assert take(RedisQueue(client))
        time.sleep(0.05)
    assert take(queue) is None
    assert "gave up" in queue.collect(number, ())["0001"]["error"]


def test_check_given_back_is_taken_again_at_once(client):
    leaving, staying = RedisQueue(client), RedisQueue(client)
    leaving.submit(some_jobs(1))
    leaving.give_back(take(leaving))
    leaving.leave()
    assert take(staying)
    assert [each["name"].startswith(staying.name) for each in client.xinfo_consumers("blast-radius:jobs", "workers")] \
        == [True]


def test_closed_batch_is_dropped(client):
    queue = RedisQueue(client)
    number = queue.submit(some_jobs(3))
    taken = take(queue)
    queue.close_batch(number)
    assert not queue.renew(taken)
    assert take(queue) is None


def test_files_of_the_worker_need_its_permission(client):
    source = {"path": str(EXAMPLES / "toy" / "breaks")}
    careful, open_ = RedisQueue(client), RedisQueue(client, local_paths=True)
    number = careful.submit(some_jobs(1, source))
    assert take(careful) is None
    assert "--local-paths" in careful.collect(number, ())["0001"]["error"]
    open_.submit(some_jobs(1, source))
    assert take(open_)


def test_emptied_redis_is_noticed(client):
    queue = RedisQueue(client)
    number = queue.submit(some_jobs(1))
    client.flushall()
    with pytest.raises(QueueError, match="no longer has this batch"):
        queue.collect(number, ())
    assert take(queue) is None  # and the queue is made again
    queue.submit(some_jobs(1))
    assert take(queue)
