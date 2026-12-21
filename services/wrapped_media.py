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
A job is one (year, subject, kind) and its id says so: ``2026:6959:video``
for a player, ``2026:g7:video`` for a clan.
Asking twice for the same thing is a no-op, which is all the dedupe needed.

    wrapped:media:job:{year}:{subject}:{kind}   hash: status, priority, attempts,
                                            requested_by, created_at,
                                            claimed_at, worker, url, error
    wrapped:media:q:{kind}:{hi|lo}          list of job ids (LPUSH / RPOP)
    wrapped:media:leases                    zset job id -> lease expiry (epoch)

A claimed job holds a lease. A renderer that dies leaves it to expire, and the
next claim puts it back on its queue, up to MAX_ATTEMPTS. A finished file goes
to B2 under ``dt_img/wrapped/`` (no prune job touches that prefix) and its URL is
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

# One OSRS track per persona, by name. Every name must be in the hosted
# catalog (services/wrapped_music.TRACKS): the claim route sends the worker its
# download URL, so the render PC needs no music folder of its own.
DEFAULT_TRACK = "Scape Main"
PERSONA_TRACKS = {
    "raider": "Armadyl Alliance",
    "slayer": "Attack 1",
    "pet_magnet": "Newbie Melody",
    "spoon": "Harmony",
    "dry": "Autumn Voyage",
    "boss_hunter": "Venture",
    "grinder": "Adventure",
    "night_owl": "Dream",
    "weekend": "Sea Shanty 2",
    "pker": "Wilderness",
    "delver": "Spirit",
    "collector": "Medieval",
    "adventurer": DEFAULT_TRACK,
}


def pick_track(persona_key: str | None) -> str:
    return PERSONA_TRACKS.get(persona_key or "", DEFAULT_TRACK)


# --------------------------------------------------------------------------- #
# Keys
# --------------------------------------------------------------------------- #

def subject_key(subject) -> str:
    """A story's subject in ids, keys and signatures: a player id (``6959``)
    or a clan as ``g{group_id}`` (``g7``)."""
    if isinstance(subject, str) and subject.startswith("g"):
        gid = subject[1:]
        if not gid.isdigit():
            raise ValueError(f"bad clan subject {subject!r}")
        return f"g{int(gid)}"
    return str(int(subject))


def parse_subject(raw: str):
    """``"6959"`` -> 6959, ``"g7"`` -> ``"g7"``."""
    return subject_key(raw) if raw.startswith("g") else int(raw)


def group_id_of(subject) -> int | None:
    return int(subject[1:]) if isinstance(subject, str) and subject.startswith("g") else None


def job_id(year: int, subject, kind: str) -> str:
    return f"{int(year)}:{subject_key(subject)}:{kind}"


def parse_job_id(jid: str) -> tuple:
    """``(year, subject, kind)``; subject is an int for a player, ``"g7"`` for a clan."""
    year, subject, kind = jid.split(":")
    if kind not in KINDS:
        raise ValueError(f"bad kind in job id {jid!r}")
    return int(year), parse_subject(subject), kind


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

def enqueue(conn, year: int, subject, kind: str, *, priority: str = "lo",
            requested_by: int | None = None, force: bool = False,
            now: float | None = None) -> str:
    """Queue a render. Returns what happened: ``queued``, ``promoted`` (an
    already-queued batch job moved up to on-demand), or the job's existing
    status (``queued`` / ``rendering`` / ``done`` / ``failed``) when there was
    nothing to do. ``force`` re-renders a done or failed job."""
    if kind not in KINDS or priority not in PRIORITIES:
        raise ValueError("bad kind or priority")
    now = time.time() if now is None else now
    jid = job_id(year, subject, kind)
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
                year, subject, _ = parse_job_id(jid)
                # player_id stays for renderers that name files by it; for a
                # clan it carries the "g7" subject.
                return {"job_id": jid, "year": year, "subject": subject_key(subject),
                        "player_id": subject, "kind": kind, "attempt": attempts}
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


def status(conn, year: int, subject) -> dict:
    """``{kind: {status, url?, error?}}`` for one story; kinds never asked for
    are absent."""
    out = {}
    for kind in KINDS:
        job = _job(conn, job_id(year, subject, kind))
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

def capture_signature(token: str, subject, year: int, exp: int) -> str:
    """Must match web lib/wrapped-capture.ts captureSignature."""
    msg = f"wrapped-image:{subject_key(subject)}:{int(year)}:{int(exp)}".encode()
    return hmac.new(token.encode(), msg, hashlib.sha256).hexdigest()


def capture_url(site: str, token: str, subject, year: int,
                now: float | None = None, ttl: int = CAPTURE_LINK_SECONDS) -> str:
    """A link to one story's capture page that works for ``ttl`` seconds, for
    a renderer that must not hold the token itself."""
    now = time.time() if now is None else now
    exp = int(now) + int(ttl)
    sig = capture_signature(token, subject, year, exp)
    gid = group_id_of(subject)
    path = (f"/wrapped-image/groups/{gid}/{int(year)}" if gid is not None
            else f"/wrapped-image/{int(subject)}/{int(year)}")
    return f"{site.rstrip('/')}{path}?exp={exp}&sig={sig}"


# The storage key may only write under dt_img/ (B2 answers "not entitled"
# anywhere else). No prune job or lifecycle rule touches dt_img/wrapped/.
STORAGE_PREFIX = "dt_img/wrapped"


def object_key(year: int, subject, kind: str) -> str:
    """Unguessable, so a file is only found through the story that links it."""
    return (f"{STORAGE_PREFIX}/{int(year)}/{subject_key(subject)}/"
            f"{kind}-{secrets.token_hex(8)}.{EXTENSIONS[kind]}")


def owns_object_key(key: str, year: int, subject, kind: str) -> bool:
    prefix = f"{STORAGE_PREFIX}/{int(year)}/{subject_key(subject)}/{kind}-"
    return key.startswith(prefix) and key.endswith("." + EXTENSIONS[kind]) and ".." not in key


def attach_media(session, subject, year: int, kind: str, url: str, meta: dict | None = None) -> bool:
    """Record a finished file on the stored story. False when the story is
    gone (recomputed away), in which case the file is simply not linked."""
    gid = group_id_of(subject)
    if gid is not None:
        from services.wrapped_group import load_group_wrapped as _load, save_group_wrapped as _save
        key = gid
    else:
        from services.wrapped import load_wrapped as _load, save_wrapped as _save
        key = int(subject)

    payload = _load(session, key, year)
    if payload is None:
        return False
    media = payload.setdefault("media", {})
    media[kind] = {"url": url, "through": payload.get("through"),
                   "made_at": datetime.now().isoformat(timespec="seconds"),
                   **(meta or {})}
    _save(session, key, year, payload)
    return True
