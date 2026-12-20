"""Which of the repo's files a running service has actually loaded.

``scripts/release.py`` decides whether a unit runs older code than the disk.
Walking imports statically over-answers badly: lazy imports inside functions
chain nearly the whole repo into every unit (~560 files each), so any change
would mean "restart everything". The process itself knows the truth, so every
service reports it: a daemon thread lists the repo files in ``sys.modules``
a minute after start and every ten minutes after (lazy imports keep landing),
into the hash ``release:loaded:{unit}``, one field per pid. Readers ignore a
field older than ``TTL`` (30 min), so dead workers age out; the hash itself
expires when no process of the unit reports. One key per unit on purpose: the
first version used a key per pid and found them with SCAN, which walks the
whole keyspace (millions of keys) and took health_watch past its timeout.

Only processes running as a ``droptracker-*`` systemd unit report; scripts run
by hand and test runs do not. Fail-open throughout: this must never affect the
service.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY_PREFIX = "release:loaded:"
FIRST_DELAY = 60
INTERVAL = 600
TTL = 1800

_started = False


def unit_name(cgroup_text: str | None = None) -> str | None:
    """The systemd unit this process runs in, from /proc/self/cgroup."""
    if cgroup_text is None:
        try:
            with open("/proc/self/cgroup", encoding="utf-8") as fh:
                cgroup_text = fh.read()
        except OSError:
            return None
    for line in cgroup_text.splitlines():
        for part in line.rsplit("/", 2):
            if part.startswith("droptracker-") and part.endswith(".service"):
                return part[: -len(".service")]
    return None


def loaded_files(modules=None, repo: str = REPO) -> list[str]:
    """Repo-relative paths of the source files behind loaded modules."""
    modules = sys.modules if modules is None else modules
    root = repo.rstrip(os.sep) + os.sep
    out = set()
    for mod in list(modules.values()):
        path = getattr(mod, "__file__", None)
        if not path or not path.endswith(".py") or not path.startswith(root):
            continue
        rel = path[len(root):]
        if rel.startswith(("venv" + os.sep, "tests" + os.sep)):
            continue
        out.add(rel)
    return sorted(out)


def key(unit: str) -> str:
    return f"{KEY_PREFIX}{unit}"


def report(unit: str, conn=None) -> None:
    try:
        if conn is None:
            from utils.redis import redis_client

            conn = redis_client.client
        payload = json.dumps({"at": int(time.time()), "files": loaded_files()})
        pipe = conn.pipeline()
        pipe.hset(key(unit), str(os.getpid()), payload)
        pipe.expire(key(unit), TTL)
        pipe.execute()
    except Exception:
        pass


def start() -> bool:
    """Begin reporting, once per process. Returns whether it started."""
    global _started
    if _started or "pytest" in sys.modules:
        return False
    unit = unit_name()
    if unit is None:
        return False
    _started = True

    def run():
        time.sleep(FIRST_DELAY)
        while True:
            report(unit)
            time.sleep(INTERVAL)

    threading.Thread(target=run, name="loaded-modules", daemon=True).start()
    return True


def read(conn, unit: str, now: float | None = None) -> tuple[set[str], int]:
    """(union of files every live process of the unit reported, processes)."""
    now = time.time() if now is None else now
    files: set[str] = set()
    n = 0
    for raw in (conn.hgetall(key(unit)) or {}).values():
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if now - float(data.get("at") or 0) > TTL:
            continue    # a worker that stopped reporting
        files.update(data.get("files") or [])
        n += 1
    return files, n
