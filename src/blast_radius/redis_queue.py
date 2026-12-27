"""Share checks between machines through Redis (6.2 or newer).

The checks are entries in one Redis stream, read by a consumer group. An entry
stays "pending" for the worker that took it until a result is saved. Workers renew
what they hold, so an entry that has not been renewed for LEASE_SECONDS belongs to a
worker that is gone, and the next free worker takes it over.
"""
import json
import os
import socket
import time
import uuid

from .batch import Taken
from .spec import SpecError, parse_spec

JOBS = "blast-radius:jobs"
GROUP = "workers"
LEASE_SECONDS = 60
MAX_TRIES = 3  # a check that takes its worker down with it must not go on to every other worker
KEEP_SECONDS = 7 * 24 * 3600
WAIT_MS = 2000
OUTAGE_SECONDS = 300  # how long a worker keeps trying to save a result
# Renew only what is still ours and still wanted, in one step.
RENEW = """
local held = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[2], ARGV[2], 1)
if #held == 0 or held[1][2] ~= ARGV[3] or redis.call('GET', KEYS[2]) ~= 'open' then return 0 end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[3], 0, ARGV[2], 'JUSTID')
return 1
"""


class QueueError(RuntimeError):
    pass


def connect(url):
    try:
        import redis
    except ImportError:
        raise QueueError("the Redis queue needs one more package: pip install 'blast-radius[redis]'") from None
    try:
        client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=15, socket_connect_timeout=10,
                                      health_check_interval=30)
        client.ping()
    except (redis.RedisError, ValueError, OSError) as exc:
        # The URL can hold a password, so it is not repeated here.
        raise QueueError(f"could not connect to Redis: {type(exc).__name__}") from None
    return client


def state(batch):
    return f"blast-radius:batch:{batch}"


def saved(batch):
    return f"blast-radius:batch:{batch}:results"


class RedisQueue:
    def __init__(self, client, local_paths=False, progress=lambda message: None):
        import redis
        self.errors = redis
        self.away = (redis.ConnectionError, redis.TimeoutError)  # Redis may come back
        self.client = client
        self.local_paths = local_paths
        self.progress = progress
        self.name = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.renewal = client.register_script(RENEW)
        try:
            self._make_group()
        except redis.RedisError as exc:
            raise QueueError(f"Redis refused to make the queue: {exc}") from exc

    def _make_group(self):
        try:
            self.client.xgroup_create(JOBS, GROUP, id="0", mkstream=True)
        except self.errors.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):  # it is there already
                raise

    # For the one who submits

    def submit(self, jobs):
        batch = uuid.uuid4().hex
        with self.client.pipeline() as pipe:
            pipe.set(state(batch), "open", ex=KEEP_SECONDS)
            for job in jobs:
                pipe.xadd(JOBS, {"batch": batch, "job": json.dumps(job)})
            pipe.execute()
        return batch

    def collect(self, batch, known):
        """Results that are not known yet, by job id."""
        try:
            if self.client.get(state(batch)) is None:
                raise QueueError("Redis no longer has this batch, so the rest of its results will not come")
            new = [key for key in self.client.hkeys(saved(batch)) if key not in known]
            return {key: json.loads(value) for key, value in zip(new, self.client.hmget(saved(batch), new))} \
                if new else {}
        except self.away:
            return {}  # the workers go on without us, so wait for Redis to come back

    def close_batch(self, batch):
        """Workers drop what is left of a closed batch."""
        try:
            self.client.set(state(batch), "closed", ex=KEEP_SECONDS)
            self.client.expire(saved(batch), KEEP_SECONDS)
        except self.errors.RedisError as exc:
            self.progress(f"could not tell the workers to stop: {type(exc).__name__}")

    def workers(self):
        try:
            return sum(each["idle"] < LEASE_SECONDS * 1000 for each in self.client.xinfo_consumers(JOBS, GROUP))
        except self.errors.RedisError:
            return 0

    # For workers

    def take(self, slot):
        """The next check. Its job is empty if there is none at the moment."""
        consumer = f"{self.name}-{slot}"
        try:
            entry = self._next(consumer)
            if entry is None:
                return Taken({}, 0)
            number, fields, tries = entry
            batch = fields["batch"]
            taken = Taken(json.loads(fields["job"]), self._age(number), (number, consumer, batch))
            if self.client.get(state(batch)) != "open" or self.client.hexists(saved(batch), taken.job["id"]):
                self._drop(number)
                return Taken({}, 0)
        except self.away as exc:
            self.progress(f"lost Redis ({type(exc).__name__}), trying again")
            time.sleep(5)
            return Taken({}, 0)
        except self.errors.ResponseError as exc:
            if "NOGROUP" not in str(exc):
                raise QueueError(f"Redis refused: {exc}") from exc
            self._make_group()  # someone emptied Redis
            return Taken({}, 0)
        refusal = self._refusal(taken.job, tries)
        if refusal:
            self.finish(taken, {"worker": socket.gethostname(), "label": None, "seconds": 0, "error": refusal})
            return Taken({}, 0)
        return taken

    def _next(self, consumer):
        """(entry id, fields, times it was taken), or None."""
        claimed = self.client.xautoclaim(JOBS, GROUP, consumer, int(LEASE_SECONDS * 1000), count=1)[1]
        if claimed and claimed[0][1]:
            number, fields = claimed[0]
            held = self.client.xpending_range(JOBS, GROUP, number, number, 1)
            return number, fields, held[0]["times_delivered"] if held else 1
        fresh = self.client.xreadgroup(GROUP, consumer, {JOBS: ">"}, count=1, block=WAIT_MS)
        if not fresh:
            return None
        ((_, ((number, fields),)),) = fresh
        return number, fields, 1

    def _age(self, number):
        """Seconds since an entry was added, both by the clock of Redis."""
        seconds, micros = self.client.time()
        return max(0, seconds + micros / 1e6 - int(number.split("-")[0]) / 1000)

    def _refusal(self, job, tries):
        if tries > MAX_TRIES:
            return f"gave up, because {MAX_TRIES} workers stopped while they ran this check"
        spec = job["spec"]
        paths = [each for each in (spec["library"]["old"], spec["library"]["new"], spec["dependent"]["source"])
                 if isinstance(each, dict) and "path" in each]
        if paths and not self.local_paths:
            return "it needs files from the worker's own disk, which this worker allows only with --local-paths"
        try:
            parse_spec(spec)
        except SpecError as exc:
            return str(exc)
        return None

    def renew(self, taken):
        """Say that we are still on it. False if it is no longer ours to do."""
        number, consumer, batch = taken.ticket
        try:
            return bool(self.renewal(keys=[JOBS, state(batch)], args=[GROUP, number, consumer]))
        except self.errors.RedisError:
            return True  # the result may still be wanted when Redis is back

    def finish(self, taken, result):
        number, _, batch = taken.ticket
        deadline = time.monotonic() + OUTAGE_SECONDS
        while True:
            try:
                with self.client.pipeline() as pipe:
                    # If two workers did the same check, the first result stands.
                    pipe.hsetnx(saved(batch), taken.job["id"], json.dumps(result))
                    pipe.expire(saved(batch), KEEP_SECONDS)
                    pipe.xack(JOBS, GROUP, number)
                    pipe.xdel(JOBS, number)
                    pipe.execute()
                return
            except self.away as exc:
                if time.monotonic() > deadline:
                    raise QueueError("lost Redis, and could not save a result there") from exc
                time.sleep(2)

    def give_back(self, taken):
        """Put it back for another worker, because this one is stopping."""
        number, _, batch = taken.ticket
        try:
            with self.client.pipeline() as pipe:
                pipe.xadd(JOBS, {"batch": batch, "job": json.dumps(taken.job)})
                pipe.xack(JOBS, GROUP, number)
                pipe.xdel(JOBS, number)
                pipe.execute()
        except self.errors.RedisError:
            pass  # another worker takes it over once it has not been renewed for a while

    def _drop(self, number):
        self.client.xack(JOBS, GROUP, number)
        self.client.xdel(JOBS, number)

    def leave(self):
        """Forget the consumers of this worker, unless they still hold something."""
        try:
            for each in self.client.xinfo_consumers(JOBS, GROUP):
                if each["name"].startswith(self.name + "-") and not each["pending"]:
                    self.client.xgroup_delconsumer(JOBS, GROUP, each["name"])
        except self.errors.RedisError:
            pass
