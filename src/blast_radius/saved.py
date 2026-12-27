"""Installed sides that later runs can use again.

Installing runs strangers' code, so nothing that code wrote may reach another
project. A side is therefore found only by a key made from everything that went
into it: the same code, given the same inputs, wrote it. Its volumes are written
once, by the container that installs it, and are read-only from then on.

A record on the host says which volumes belong to which key. It is written only
after the install succeeded and its container is gone.
"""
import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import sandbox
from .sandbox import abandoned_volumes, free_disk_mb, remove_volume

MOST = 50  # sides kept, unless BLAST_RADIUS_KEEP says otherwise
ROOM_MB = 10 * 1024  # left free for a run, above the limit at which it is stopped


@dataclass
class Side:
    volumes: tuple  # the environment and the source
    prepared: dict
    files: dict


def directory():
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "blast-radius" / "installed"


def most():
    """How many sides to keep. With 0, none are saved or used."""
    told = os.environ.get("BLAST_RADIUS_KEEP", "")
    return int(told) if told.isdecimal() else MOST


def key_for(inputs):
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _record(key):
    return directory() / f"{key}.json"


def _volumes(record):
    try:
        return tuple(json.loads(record.read_text())["volumes"])
    except (OSError, ValueError, KeyError):
        return ()


def find(key, session):
    """The saved side with this key, held for this session, or None."""
    record = _record(key)
    try:
        data = json.loads(record.read_text())
        side = Side(tuple(data["volumes"]), data["prepared"],
                    {name: text.encode("latin-1") for name, text in data["files"].items()})
    except (OSError, ValueError, KeyError):
        return None
    if not session.reuse_installed(side.volumes):
        discard(record)  # someone removed its volumes
        return None
    try:
        os.utime(record)  # the least recently used goes first
    except OSError:
        pass
    return side


def keep(key, side, session):
    """Save a side for later runs, unless another run was first or it cannot be saved."""
    record = _record(key)
    temporary = record.with_name(f".{uuid.uuid4().hex}")
    try:
        record.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary.write_text(json.dumps({
            "volumes": side.volumes, "prepared": side.prepared,
            "files": {name: data.decode("latin-1") for name, data in side.files.items()}}))
        os.link(temporary, record)  # fails if it exists, and nobody sees half of it
    except OSError:
        return False
    finally:
        temporary.unlink(missing_ok=True)
    session.keep_installed(side.volumes)
    return True


def discard(record):
    """Remove one saved side, unless a run is using it."""
    # Docker refuses to remove a volume that any container has, running or not.
    if not all([remove_volume(name) for name in _volumes(record)]):
        return False
    record.unlink(missing_ok=True)
    return True


def forget(key):
    return discard(_record(key))


def make_room(min_free_mb):
    """Remove the least recently used sides if there are too many or the disk is filling up."""
    records = []
    for record in directory().glob("*.json"):
        try:
            records.append((record.stat().st_mtime, record))
        except OSError:
            pass  # another run removed it
    left = len(records)
    for _, record in sorted(records):
        if left < most() and free_disk_mb() >= min_free_mb + ROOM_MB:
            break
        left -= discard(record)


def clean(everything=False):
    """Remove what killed runs left behind, and with `everything` the saved sides too."""
    count = sandbox.clean()  # first, because its containers hold volumes
    abandoned = set(abandoned_volumes(directory()))
    records = list(directory().glob("*.json"))
    saved = {name for record in records for name in _volumes(record)}
    count += sum(remove_volume(name) for name in abandoned - saved)
    return count + (sum(discard(record) for record in records) if everything else 0)
