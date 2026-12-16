"""Wrapped media jobs: who gets a GIF or a video, the queue the renderers
drain, and where the finished file goes.

Who renders what
----------------
* ``gif``: a short silent teaser for the DM and for sharing. Cheap (about 20 s
  of one CPU), so the prod box can render these itself.
* ``video``: the full story with a soundtrack, about 90 s at 720x1280. Heavy,
  so it renders on the owner's PC (``scripts/wrapped_render_worker.py``), which
  pulls jobs from the intake API (``api/routes/wrapped_render.py``).

Both run the same capture code (``services/wrapped_capture.py``).

Who gets one
------------
* Claimed accounts in a paid group: queued automatically, low priority
  (``scripts/queue_wrapped_media.py``).
* Everyone else: on demand, when the account's owner asks on the site; their
  request jumps the batch (high priority).

Queue (Redis, no table)
-----------------------
A job is one (year, player, kind) and its id says so: ``2026:6959:video``.
Asking twice for the same thing is a no-op, which is all the dedupe needed.

    wrapped:media:job:{year}:{pid}:{kind}   hash: status, priority, attempts,
                                            requested_by, created_at,
                                            claimed_at, worker, url, error
    wrapped:media:q:{kind}:{hi|lo}          list of job ids (LPUSH / RPOP)
    wrapped:media:leases                    zset job id -> lease expiry (epoch)

A claimed job holds a lease. A renderer that dies leaves it to expire, and the
next claim puts it back on its queue, up to MAX_ATTEMPTS. A finished file goes
to B2 under ``wrapped/`` (no prune job touches that prefix) and its URL is
written into the stored story (``payload["media"][kind]``), so the site, the
DM and the archive read it from one place. Recomputing a story drops its
media, which is right: the video showed the old numbers.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from datetime import datetime

KINDS = ("gif", "video")
PRIORITIES = ("hi", "lo")
MAX_ATTEMPTS = 3
# How long a renderer may hold a job before it is presumed dead. A video is
# minutes on a GPU and tens of minutes on a CPU; the worker renews by
# finishing, not by heartbeat.
LEASE_SECONDS = {"gif": 15 * 60, "video": 60 * 60}
# The signed capture link outlives the lease, so a slow render never finds its
# own page shut.
CAPTURE_LINK_SECONDS = 2 * 3600
JOB_TTL_SECONDS = 120 * 24 * 3600  # kept past the season, then forgotten

CONTENT_TYPES = {"gif": "image/gif", "video": "video/mp4"}
EXTENSIONS = {"gif": "gif", "video": "mp4"}

# One OSRS track per persona. The renderer looks for "<track>.<ext>" in its
# music folder (the files are not in the repo) and falls back to DEFAULT_TRACK,
# then to silence.
DEFAULT_TRACK = "Scape Main"
PERSONA_TRACKS = {
    "raider": "Undercurrent",
    "slayer": "Dangerous Way",
    "pet_magnet": "Newbie Melody",
    "spoon": "Harmony",
    "dry": "Autumn Voyage",
    "boss_hunter": "Wilderness",
    "grinder": "Adventure",
    "night_owl": "Nightfall",
    "weekend": "Sea Shanty 2",
    "pker": "Wilderness 2",
    "delver": "Into the Abyss",
    "collector": "Medieval",
    "adventurer": DEFAULT_TRACK,
}


def pick_track(persona_key: str | None) -> str:
    return PERSONA_TRACKS.get(persona_key or "", DEFAULT_TRACK)


# --------------------------------------------------------------------------- #
# Keys
# --------------------------------------------------------------------------- #

def job_id(year: int, player_id: int, kind: str) -> str:
    return f"{int(year)}:{int(player_id)}:{kind}"


def parse_job_id(jid: str) -> tuple[int, int, str]:
    year, pid, kind = jid.split(":")
    if kind not in KINDS:
        raise ValueError(f"bad kind in job id {jid!r}")
    return int(year), int(pid), kind


def job_key(jid: str) -> str:
    return f"wrapped:media:job:{jid}"


def queue_key(kind: str, priority: str) -> str:
    return f"wrapped:media:q:{kind}:{priority}"


LEASES_KEY = "wrapped:media:leases"


def _s(v) -> str:
    return v.decode() if isinstance(v, bytes) else ("" if v is None else str(v))


def _job(conn, jid: str) -> dict:
    raw = conn.hgetall(job_key(jid)) or {}
    return {_s(k): _s(v) for k, v in raw.items()}


# --------------------------------------------------------------------------- #
# Queue
# --------------------------------------------------------------------------- #

def enqueue(conn, year: int, player_id: int, kind: str, *, priority: str = "lo",
            requested_by: int | None = None, force: bool = False,
            now: float | None = None) -> str:
    """Queue a render. Returns what happened: ``queued``, ``promoted`` (an
    already-queued batch job moved up to on-demand), or the job's existing
    status (``queued`` / ``rendering`` / ``done`` / ``failed``) when there was
    nothing to do. ``force`` re-renders a done or failed job."""
    if kind not in KINDS or priority not in PRIORITIES:
        raise ValueError("bad kind or priority")
    now = time.time() if now is None else now
    jid = job_id(year, player_id, kind)
    job = _job(conn, jid)
    status = job.get("status")
    if status == "queued" and priority == "hi" and job.get("priority") == "lo":
        # Someone asked: move it from the batch queue to the front.
        conn.lrem(queue_key(kind, "lo"), 0, jid)
        conn.lpush(queue_key(kind, "hi"), jid)
        conn.hset(job_key(jid), mapping={"priority": "hi"})
        if requested_by is not None:
            conn.hset(job_key(jid), mapping={"requested_by": int(requested_by)})
        return "promoted"
    if status in ("queued", "rendering"):
        return status
    if status in ("done", "failed") and not force:
        return status
    conn.delete(job_key(jid))
    conn.hset(job_key(jid), mapping={
        "status": "queued", "priority": priority, "attempts": 0,
        "requested_by": "" if requested_by is None else int(requested_by),
        "created_at": int(now),
    })
    conn.expire(job_key(jid), JOB_TTL_SECONDS)
    conn.lpush(queue_key(kind, priority), jid)
    return "queued"


def reclaim_expired(conn, now: float | None = None) -> int:
    """Put jobs whose renderer went quiet back on their queue (or fail them
    once they have used up their attempts)."""
    now = time.time() if now is None else now
    moved = 0
    for raw in conn.zrangebyscore(LEASES_KEY, "-inf", now):
        jid = _s(raw)
        if not conn.zrem(LEASES_KEY, jid):
            continue  # another claimer got there first
        job = _job(conn, jid)
        if job.get("status") != "rendering":
            continue
        _requeue_or_fail(conn, jid, job, "lease expired (renderer stopped answering)")
        moved += 1
    return moved


def _requeue_or_fail(conn, jid: str, job: dict, error: str) -> str:
    attempts = int(job.get("attempts") or 0)
    if attempts >= MAX_ATTEMPTS:
        conn.hset(job_key(jid), mapping={"status": "failed", "error": error[:500]})
        return "failed"
    _, _, kind = parse_job_id(jid)
    conn.hset(job_key(jid), mapping={"status": "queued", "error": error[:500]})
    conn.rpush(queue_key(kind, job.get("priority") or "lo"), jid)  # next out
    return "queued"


def claim(conn, kinds, worker: str, now: float | None = None) -> dict | None:
    """Hand the next job to a renderer: on-demand before batch, ``kinds`` in
    the order given. None when there is nothing to do."""
    now = time.time() if now is None else now
    reclaim_expired(conn, now)
    for priority in PRIORITIES:
        for kind in kinds:
            if kind not in KINDS:
                continue
            while True:
                raw = conn.rpop(queue_key(kind, priority))
                if raw is None:
                    break
                jid = _s(raw)
                job = _job(conn, jid)
                if job.get("status") != "queued":
                    continue  # stale entry (forced re-render, expired job)
                attempts = int(job.get("attempts") or 0) + 1
                conn.hset(job_key(jid), mapping={
                    "status": "rendering", "attempts": attempts,
                    "claimed_at": int(now), "worker": worker[:80],
                })
                conn.zadd(LEASES_KEY, {jid: now + LEASE_SECONDS[kind]})
                year, pid, _ = parse_job_id(jid)
                return {"job_id": jid, "year": year, "player_id": pid, "kind": kind,
                        "attempt": attempts}
    return None


def holds_lease(conn, jid: str, worker: str) -> bool:
    job = _job(conn, jid)
    return job.get("status") == "rendering" and job.get("worker") == worker[:80]


def mark_done(conn, jid: str, url: str, object_key: str) -> None:
    conn.zrem(LEASES_KEY, jid)
    conn.hset(job_key(jid), mapping={"status": "done", "url": url, "object_key": object_key,
                                     "error": "", "done_at": int(time.time())})


def mark_failed(conn, jid: str, error: str) -> str:
    conn.zrem(LEASES_KEY, jid)
    return _requeue_or_fail(conn, jid, _job(conn, jid), error)


def status(conn, year: int, player_id: int) -> dict:
    """``{kind: {status, url?, error?}}`` for one story; kinds never asked for
    are absent."""
    out = {}
    for kind in KINDS:
        job = _job(conn, job_id(year, player_id, kind))
        if not job:
            continue
        entry = {"status": job.get("status") or "queued"}
        if job.get("url"):
            entry["url"] = job["url"]
        out[kind] = entry
    return out


def queue_depths(conn) -> dict:
    return {f"{k}:{p}": int(conn.llen(queue_key(k, p)) or 0) for k in KINDS for p in PRIORITIES}


# --------------------------------------------------------------------------- #
# Capture link and storage
# --------------------------------------------------------------------------- #

def capture_signature(token: str, player_id: int, year: int, exp: int) -> str:
    """Must match web lib/wrapped-capture.ts captureSignature."""
    msg = f"wrapped-image:{int(player_id)}:{int(year)}:{int(exp)}".encode()
    return hmac.new(token.encode(), msg, hashlib.sha256).hexdigest()


def capture_url(site: str, token: str, player_id: int, year: int,
                now: float | None = None, ttl: int = CAPTURE_LINK_SECONDS) -> str:
    """A link to one story's capture page that works for ``ttl`` seconds, for
    a renderer that must not hold the token itself."""
    now = time.time() if now is None else now
    exp = int(now) + int(ttl)
    sig = capture_signature(token, player_id, year, exp)
    return f"{site.rstrip('/')}/wrapped-image/{int(player_id)}/{int(year)}?exp={exp}&sig={sig}"


def object_key(year: int, player_id: int, kind: str) -> str:
    """Unguessable, so a file is only found through the story that links it."""
    return (f"wrapped/{int(year)}/{int(player_id)}/"
            f"{kind}-{secrets.token_hex(8)}.{EXTENSIONS[kind]}")


def owns_object_key(key: str, year: int, player_id: int, kind: str) -> bool:
    prefix = f"wrapped/{int(year)}/{int(player_id)}/{kind}-"
    return key.startswith(prefix) and key.endswith("." + EXTENSIONS[kind]) and ".." not in key


def attach_media(session, player_id: int, year: int, kind: str, url: str, meta: dict | None = None) -> bool:
    """Record a finished file on the stored story. False when the story is
    gone (recomputed away), in which case the file is simply not linked."""
    from services.wrapped import load_wrapped, save_wrapped

    payload = load_wrapped(session, player_id, year)
    if payload is None:
        return False
    media = payload.setdefault("media", {})
    media[kind] = {"url": url, "through": payload.get("through"),
                   "made_at": datetime.now().isoformat(timespec="seconds"),
                   **(meta or {})}
    save_wrapped(session, player_id, year, payload)
    return True
