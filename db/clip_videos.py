"""Videos (MP4) of recorder clips, made on rented machines.

A clip is a small recording (``db.player_clips``). A video of it is made only

* for a notification in a clan that has ``post_clip_videos`` on, which it is
  unless the clan turned it off (``post``),
* when the clip's owner asks and their browser cannot make one (``request``),
* for a Bug Tester's upload while the ``clip_auto_videos`` flag is on
  (``tester``).

The steps, moved along by :func:`tick` in the core bot:

1. The notification sender writes down the message it posted
   (:func:`record_post`). The clip arrives a little later; they are matched by
   the submission's guid.
2. ``preparing``: a Fly machine is started. It asks ``/clip-render/next`` for
   work and makes the recording playable (``db.player_clips``). Clips a player
   opens on the website are made playable the same way, without a video.
3. ``queued``: it is given the playable clip (:func:`claim`), sends the video
   back (:func:`finish`), and stops by itself when there is nothing left.
4. ``services/clip_video_posts.py`` adds the video to the Discord message.

**Who sees names.** Only a ``post`` video is made with nearby players' names
and chat (``names``). It goes to the clan's own Discord and nowhere else: its
files are called ``{clip id}.group.*``, no website route reads them, and they
are deleted as soon as the last message has the video.

``CLIP_ROOT/render.json`` (never in git) switches all of this on::

    {"app": ..., "token": ..., "machines": [...],   the Fly app, its deploy token
     "key_sha256": ...,                             of the machines' own key
     "hourly_usd": 0.1833, "idle_usd_month": 0.38,  for the admin page's estimate
     "paused": true,                                no new videos, for now;
                                                    opened clips still work
     "posters": true}                               the machines' worker also draws
                                                    preview pictures (``db.clip_posters``)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from db import player_clips as clips

#: The groups every player is in, or that only holds defaults.
SHARED_GROUPS = (1, 2)
SETTING = "post_clip_videos"
#: Where the video and the screenshot go in the post (``utils.clip_card.LAYOUTS``).
LAYOUT_SETTING = "clip_video_layout"
#: Whether the post gets the button that opens the website's viewer.
VIEWER_SETTING = "clip_viewer_button"
#: Notification rows about one player's own submission.
POST_TYPES = frozenset({"drop", "pb", "ca", "clog", "pet", "level_up", "quest",
                        "diary", "death", "slayer"})

#: Discord takes 10 MB in a server without boosts; our nginx takes 16.
MAX_POST_BYTES = 9_500_000
#: A message that is waiting for its video: its first, or one made again (``remake_post``).
OPEN = ("matched", "remake")
MAX_VIDEO_BYTES = 15_000_000
#: How long a message waits for its clip, and a video may take altogether.
CLIP_WAIT = timedelta(minutes=30)
VIDEO_WAIT = timedelta(hours=3)
#: A machine that said nothing for this long has lost the job.
STUCK = timedelta(minutes=25)
MAX_TRIES = 2
#: A ceiling on what a mistake or abuse can cost.
MAX_DAY, MAX_DAY_PLAYER = 1000, 60
MAX_WAITING_PLAYER = 3
JOBS_PER_MACHINE = 4
#: Preview pictures alone start a machine at most this often.
POSTER_WAKE = timedelta(minutes=5)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def config() -> dict | None:
    """The Fly settings, or None while videos are not set up."""
    try:
        with open(os.path.join(clips.CLIP_ROOT, "render.json"), encoding="utf-8") as f:
            found = json.load(f)
        return found if found.get("app") and found.get("token") else None
    except (OSError, ValueError, AttributeError):
        return None


def switched_on() -> bool:
    """Whether new videos are being taken on."""
    cfg = config()
    return cfg is not None and not cfg.get("paused")


def key_ok(header: str | None) -> bool:
    """Whether an ``Authorization`` header holds the render machines' key."""
    want = (config() or {}).get("key_sha256") or ""
    key = (header or "").removeprefix("Bearer ").strip()
    have = hashlib.sha256(key.encode()).hexdigest()
    return bool(want and key) and hmac.compare_digest(have, want)


def _suffix(names: bool, kind: str) -> str:
    return (".group" if names else "") + kind


def video_path(render) -> str:
    return clips.clip_path(render.player_id, render.clip_id, _suffix(render.names, ".mp4"))


def bundle_path(render) -> str:
    return clips.clip_path(render.player_id, render.clip_id, _suffix(render.names, ".bundle.gz"))


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


# --------------------------------------------------------------------------- #
# 1. Messages that want a video
# --------------------------------------------------------------------------- #
def record_post(s, *, group_id, player_id, notification_type, guids, guild_id,
                channel_id, message_id) -> bool:
    """Remember a message just posted, if its clan has videos on. Commits.

    The message must be in the clan's own server: a clan may point a channel
    setting at another one, and names must not end up there.
    """
    from db.models import ClipPost, Group
    from utils import group_config

    guids = [str(g) for g in guids if g][:30]
    if (notification_type not in POST_TYPES or not guids or player_id is None
            or group_id is None or group_id in SHARED_GROUPS or not guild_id):
        return False
    if not group_config.is_truthy(group_config.get_effective(s, group_id, SETTING)):
        return False
    if not switched_on():
        return False
    own = s.query(Group.guild_id).filter(Group.group_id == group_id).scalar()
    if str(own or "") != str(guild_id):
        return False
    s.add(ClipPost(group_id=group_id, player_id=player_id, channel_id=str(channel_id),
                   message_id=str(message_id), guids=json.dumps(guids), status="waiting",
                   tries=0, created_at=utcnow()))
    s.commit()
    return True


def _clip_guids(clip) -> set:
    try:
        return {m[2] for m in json.loads(clip.moments or "[]") if m[2]}
    except (ValueError, TypeError, IndexError):
        return set()


def match_posts(s, now: datetime) -> None:
    from db.models import ClipPost, PlayerClip

    # Nearly every notification waits here for a clip that never comes, so
    # start from the few players who sent one: reading the oldest posts first
    # would keep a new one waiting behind hundreds of others.
    found = (s.query(PlayerClip)
             .filter(PlayerClip.created_at >= now - CLIP_WAIT - timedelta(minutes=10)).all())
    waiting = (s.query(ClipPost)
               .filter(ClipPost.status == "waiting",
                       ClipPost.player_id.in_({c.player_id for c in found}))
               .order_by(ClipPost.id).all()) if found else []
    known = [(c, _clip_guids(c)) for c in found]
    for post in waiting:
        guids = set(json.loads(post.guids))
        clip = next((c for c, has in known if c.player_id == post.player_id and has & guids), None)
        if clip is None:
            continue
        post.clip_id = clip.id
        try:
            request_render(s, clip, names=True, reason="post", now=now)
            post.status = "matched"
        except clips.ClipError as refused:
            post.status, post.error = "failed", refused.message
    s.flush()
    (s.query(ClipPost)
     .filter(ClipPost.status == "waiting", ClipPost.created_at < now - CLIP_WAIT)
     .update({"status": "expired"}, synchronize_session="evaluate"))
    s.commit()


# --------------------------------------------------------------------------- #
# 2. Asking for a video
# --------------------------------------------------------------------------- #
def find_render(s, clip_id: str, names: bool):
    from db.models import ClipRender

    return (s.query(ClipRender)
            .filter(ClipRender.clip_id == clip_id, ClipRender.names == names).first())


def request_render(s, clip, *, names: bool, reason: str, now: datetime | None = None):
    """The clip's video, on its way if it was not made yet. The caller commits."""
    from db.models import ClipRender

    now = now or utcnow()
    render = find_render(s, clip.id, names)
    if render is not None:
        if render.status in ("preparing", "queued", "rendering"):
            return render
        if render.status == "done" and os.path.isfile(video_path(render)):
            return render
        if render.status == "failed" and now - (render.finished_at or now) < timedelta(minutes=10):
            return render
    if not switched_on():
        raise clips.ClipError(503, "not_set_up", "Videos cannot be made right now.")
    today = s.query(ClipRender).filter(ClipRender.created_at >= now - timedelta(days=1))
    mine = today.filter(ClipRender.player_id == clip.player_id)
    if today.count() >= MAX_DAY or mine.count() >= MAX_DAY_PLAYER:
        raise clips.ClipError(429, "video_limit", "Too many videos were made today. Try again tomorrow.")
    if reason == "request" and mine.filter(ClipRender.status.in_(
            ("preparing", "queued", "rendering"))).count() >= MAX_WAITING_PLAYER:
        raise clips.ClipError(429, "busy", "Your other videos are still being made.")
    if render is None:
        render = ClipRender(clip_id=clip.id, player_id=clip.player_id, names=names)
        s.add(render)
    render.reason, render.status, render.tries = reason, "preparing", 0
    render.created_at, render.claimed_at, render.finished_at = now, None, None
    render.seconds = render.bytes = render.error = None
    clips.queue_conversion(clip.player_id, clip.id, group=names)
    s.flush()
    return render


def render_state(render) -> dict:
    """What the owner is told: ``none``, ``waiting``, ``ready`` or ``failed``."""
    if render is None:
        return {"state": "none", "error": None}
    if render.status == "done":
        there = os.path.isfile(video_path(render))
        return {"state": "ready" if there else "none", "error": None}
    if render.status == "failed":
        return {"state": "failed", "error": "The video could not be made."}
    return {"state": "waiting", "error": None}


def after_upload(s, player, clip_id: str) -> bool:
    """A Bug Tester's clip gets a video by itself while the flag is on. Commits."""
    from db.models import PlayerClip
    from services import feature_flags, tester_roster

    if not feature_flags.is_enabled("clip_auto_videos", user_id=player.user_id):
        return False
    if player.account_hash not in tester_roster.current_account_hashes():
        return False
    request_render(s, s.get(PlayerClip, clip_id), names=False, reason="tester")
    s.commit()
    return True


# --------------------------------------------------------------------------- #
# 3. The queue the machines work through
# --------------------------------------------------------------------------- #
def _give_up(render, now: datetime, error: str) -> None:
    render.status, render.finished_at, render.error = "failed", now, error[:300]


def advance(s, now: datetime) -> int:
    """Move videos along; returns how many are ready for a machine."""
    from db.models import ClipRender, PlayerClip

    open_ones = (s.query(ClipRender)
                 .filter(ClipRender.status.in_(("preparing", "queued", "rendering")))
                 .order_by(ClipRender.id).limit(500).all())
    queued = 0
    alive = set()
    if open_ones:
        alive = {i for (i,) in s.query(PlayerClip.id).filter(
            PlayerClip.id.in_([r.clip_id for r in open_ones]))}
    for r in open_ones:
        if r.clip_id not in alive:
            _give_up(r, now, "the clip was deleted")
        elif now - r.created_at > VIDEO_WAIT:
            _give_up(r, now, "it took too long")
        elif r.status == "preparing":
            state = clips.clip_state(r.player_id, r.clip_id, group=r.names)
            if state["state"] == "ready":
                r.status = "queued"
            elif state["state"] == "failed" and state["retry"]:
                said = clips.clip_path(r.player_id, r.clip_id, _suffix(r.names, ".json"))
                if now.replace(tzinfo=timezone.utc).timestamp() - os.path.getmtime(said) > 300:
                    clips.queue_conversion(r.player_id, r.clip_id, group=r.names)
            elif state["state"] == "failed":
                _give_up(r, now, "preparing: " + str(state["error"]))
            elif state["state"] == "stored":  # Pruned, or its request got lost.
                clips.queue_conversion(r.player_id, r.clip_id, group=r.names)
        elif r.status == "rendering" and now - r.claimed_at > STUCK:
            if r.tries >= MAX_TRIES:
                _give_up(r, now, r.error or "the machine never answered")
            else:
                r.status = "queued"
        queued += r.status == "queued"
    s.commit()
    return queued


def claim(s, now: datetime | None = None) -> dict | None:
    """The next job for a machine, oldest first. Commits."""
    from db.models import ClipRender, Player

    now = now or utcnow()
    while True:
        r = (s.query(ClipRender).filter(ClipRender.status == "queued")
             .order_by(ClipRender.id).with_for_update(skip_locked=True).first())
        if r is None:
            s.rollback()
            return None
        state = clips.clip_state(r.player_id, r.clip_id, group=r.names)
        if state["state"] != "ready":
            r.status = "preparing"
            s.commit()
            continue
        r.status, r.claimed_at, r.tries = "rendering", now, r.tries + 1
        name = s.query(Player.player_name).filter(Player.player_id == r.player_id).scalar()
        job = {"id": str(r.id), "from": state["start"], "name": name or "",
               "moments": state["moments"],
               "max_bytes": MAX_POST_BYTES if r.names else MAX_VIDEO_BYTES}
        s.commit()
        return job


def _working(s, render_id: int):
    from db.models import ClipRender

    r = s.get(ClipRender, render_id)
    return r if r is not None and r.status == "rendering" else None


def job_bundle(s, render_id: int) -> str | None:
    r = _working(s, render_id)
    path = bundle_path(r) if r else None
    return path if path and os.path.isfile(path) else None


def finish(s, render_id: int, video: bytes, now: datetime | None = None) -> None:
    """Keep a machine's video. Commits. :class:`ClipError` when it is refused."""
    from db.models import PlayerClip

    now = now or utcnow()
    r = _working(s, render_id)
    if r is None:
        raise clips.ClipError(404, "gone", "No such job.")
    if len(video) > (MAX_POST_BYTES if r.names else MAX_VIDEO_BYTES):
        raise clips.ClipError(413, "too_large", "The video is too large.")
    if video[4:8] != b"ftyp":
        raise clips.ClipError(422, "not_mp4", "That is not an MP4.")
    if s.get(PlayerClip, r.clip_id) is None:
        _give_up(r, now, "the clip was deleted")
        s.commit()
        raise clips.ClipError(404, "gone", "No such job.")
    clips._write(video_path(r), video)
    r.status, r.finished_at, r.bytes, r.error = "done", now, len(video), None
    r.seconds = max(0, round((now - r.claimed_at).total_seconds()))
    s.commit()


def job_failed(s, render_id: int, reason: str, now: datetime | None = None) -> None:
    now = now or utcnow()
    r = _working(s, render_id)
    if r is None:
        return
    reason = " ".join(reason.split())[:300] or "no reason given"
    if r.tries >= MAX_TRIES:
        _give_up(r, now, reason)
    else:
        r.status, r.error = "queued", reason
    s.commit()


# --------------------------------------------------------------------------- #
# 4. Delivery bookkeeping (the Discord calls are in services/clip_video_posts)
# --------------------------------------------------------------------------- #
def _viewer_link(clip_id: str) -> str | None:
    """The link that opens the clip in the website's viewer, for the post's
    button. A post does without rather than fail."""
    from db import clip_access
    from utils.site_urls import shared_clip_url

    try:
        return shared_clip_url(clip_id, clip_access.share_key(clip_id))
    except (OSError, ValueError) as exc:
        print(f"clip videos: no viewer link for {clip_id}: {exc}")
        return None


def deliverable(s, now: datetime, limit: int = 5) -> list[dict]:
    """Messages whose video is ready. Settles the ones that will not get one."""
    from db.models import ClipPost, PlayerClip
    from utils import group_config
    from utils.i18n import group_locale

    out = []
    for post in (s.query(ClipPost).filter(ClipPost.status.in_(OPEN))
                 .order_by(ClipPost.id).limit(200).all()):
        render = find_render(s, post.clip_id, True)
        if s.get(PlayerClip, post.clip_id) is None:
            post.status, post.error = "failed", "the clip was deleted"
        elif not group_config.is_truthy(group_config.get_effective(s, post.group_id, SETTING)):
            post.status, post.error = "failed", "videos were turned off"
        elif render is None or render.status == "failed":
            post.status = "failed"
            post.error = (render.error if render else None) or "there is no video"
        elif render.status == "done":
            if not os.path.isfile(video_path(render)):
                post.status, post.error = "failed", "the video is gone"
            elif len(out) < limit:
                out.append({"id": post.id, "channel_id": post.channel_id,
                            "message_id": post.message_id, "path": video_path(render),
                            "replace": post.status == "remake",
                            "viewer": (_viewer_link(post.clip_id) if group_config.is_truthy(
                                group_config.get_effective(s, post.group_id, VIEWER_SETTING)) else None),
                            "layout": group_config.get(s, post.group_id, LAYOUT_SETTING),
                            "locale": group_locale(s, post.group_id)})
        elif now - post.created_at > VIDEO_WAIT + CLIP_WAIT:
            post.status, post.error = "failed", "it took too long"
    s.commit()
    return out


def remake_post(s, post_id: int, now: datetime | None = None) -> None:
    """Have the video of a message made again, to take the place of the one it
    has. For a video that was made before something about videos got better.
    If the message does not take the new one it keeps the old: no reply is
    sent. Commits. Raises ``ClipError`` if no video can be made now.
    """
    from db.models import ClipPost, PlayerClip

    now = now or utcnow()
    post = s.get(ClipPost, post_id)
    clip = s.get(PlayerClip, post.clip_id) if post is not None and post.clip_id else None
    if clip is None:
        raise clips.ClipError(404, "no_clip", "That message has no clip to make a video from.")
    render = find_render(s, clip.id, True)
    if render is not None and render.status == "done":
        _unlink(video_path(render))  # Or the old one would be handed out again.
    request_render(s, clip, names=True, reason="post", now=now)
    # ``created_at`` is what "it took too long" counts from.
    post.status, post.tries, post.error, post.created_at = "remake", 0, None, now
    s.commit()


def settle_post(s, post_id: int, error: str | None = None, *, final: bool = False) -> None:
    """Write down how adding the video went; three failures are enough."""
    from db.models import ClipPost

    post = s.get(ClipPost, post_id)
    post.tries += 1
    if error is None:
        post.status, post.error = "sent", None
    else:
        post.error = error[:300]
        if final or post.tries >= 3:
            post.status = "failed"
    s.commit()


def clean_up(s) -> None:
    """Delete videos with names, and what they were made from, once posted."""
    from db.models import ClipPost, ClipRender

    recent = (s.query(ClipRender)
              .filter(ClipRender.names.is_(True), ClipRender.status.in_(("done", "failed")),
                      ClipRender.finished_at >= utcnow() - timedelta(days=2)).all())
    if not recent:
        return
    needed = {c for (c,) in s.query(ClipPost.clip_id).filter(ClipPost.status.in_(OPEN))}
    for r in recent:
        if r.clip_id not in needed:
            for kind in (".mp4", ".bundle.gz", ".json"):
                _unlink(clips.clip_path(r.player_id, r.clip_id, _suffix(True, kind)))


# --------------------------------------------------------------------------- #
# The rented machines
# --------------------------------------------------------------------------- #
def _fly(cfg: dict, path: str, post: bool = False):
    token = cfg["token"]
    auth = token if token.startswith("FlyV1 ") else "Bearer " + token
    req = urllib.request.Request(
        f"https://api.machines.dev/v1/apps/{cfg['app']}/machines{path}",
        data=b"" if post else None, headers={"Authorization": auth})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"null")


def wake(cfg: dict, queued: int) -> list[str]:
    """Start as many machines as the queue calls for. Returns what went wrong."""
    wrong = []
    for machine in cfg.get("machines", [])[:-(-queued // JOBS_PER_MACHINE)]:
        try:
            _fly(cfg, f"/{machine}/start", post=True)
        except urllib.error.HTTPError as e:
            wrong.append(f"{machine}: HTTP {e.code}")
        except (OSError, ValueError) as e:
            wrong.append(f"{machine}: {type(e).__name__}")
    return wrong


def _runs(events) -> list[list]:
    """``[started, stopped or None]`` pairs from a machine's event list.

    The list is short, so a stop may come without its start: ``[None, stop]``.
    """
    runs, start = [], None
    for e in sorted(events or [], key=lambda e: e.get("timestamp") or 0):
        at = datetime.fromtimestamp((e.get("timestamp") or 0) / 1000, timezone.utc).replace(
            tzinfo=None, microsecond=0)
        if e.get("status") == "started":
            start = start or at
        elif e.get("type") == "exit" or e.get("status") in ("stopped", "destroyed"):
            if start or e.get("type") == "exit":
                runs.append([start, at])
            start = None
    if start:
        runs.append([start, None])
    return runs


def sync_machines(s, cfg: dict, now: datetime | None = None) -> bool:
    """Note when the machines ran, and their state for the admin page.

    Returns whether any is running. Fly has no documented way to read the
    bill, so the admin page works costs out from these times.
    """
    from db.models import ClipMachineRun

    now = now or utcnow()
    machines = _fly(cfg, "")
    for m in machines:
        for start, stop in _runs(m.get("events")):
            q = s.query(ClipMachineRun).filter(ClipMachineRun.machine_id == m["id"])
            if start is None:
                run = (q.filter(ClipMachineRun.stopped_at.is_(None), ClipMachineRun.started_at <= stop)
                       .order_by(ClipMachineRun.started_at.desc()).first())
            else:
                run = q.filter(ClipMachineRun.started_at == start).first()
                if run is None:
                    run = ClipMachineRun(machine_id=m["id"], started_at=start)
                    s.add(run)
            if run is not None and stop is not None:
                run.stopped_at = stop
            s.flush()
        if m.get("state") in ("stopped", "destroyed", "suspended"):
            for run in (s.query(ClipMachineRun).filter(ClipMachineRun.machine_id == m["id"],
                                                       ClipMachineRun.stopped_at.is_(None))):
                run.stopped_at = now  # Its stop was no longer in the list.
    s.commit()
    said = {"checked_at": now.isoformat() + "Z", "machines": [
        {"id": m["id"], "name": m.get("name") or "", "state": m.get("state") or "",
         "region": m.get("region") or "",
         "cpus": ((m.get("config") or {}).get("guest") or {}).get("cpus"),
         "memory_mb": ((m.get("config") or {}).get("guest") or {}).get("memory_mb")}
        for m in machines]}
    clips._write(os.path.join(clips.CLIP_ROOT, "fly.json"), json.dumps(said).encode())
    return any(m["state"] in ("started", "starting", "stopping") for m in said["machines"])


def machine_report(s, now: datetime | None = None) -> dict | None:
    """The admin page's Fly part: states, and this and last month's estimate."""
    from db.models import ClipMachineRun

    cfg = config()
    if cfg is None:
        return None
    now = now or utcnow()
    try:
        with open(os.path.join(clips.CLIP_ROOT, "fly.json"), encoding="utf-8") as f:
            said = json.load(f)
    except (OSError, ValueError):
        said = {"checked_at": None, "machines": []}
    hourly = float(cfg.get("hourly_usd") or 0)
    this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = (this - timedelta(days=1)).replace(day=1)

    def month(start, end):
        seconds = runs = 0
        for run in (s.query(ClipMachineRun)
                    .filter(ClipMachineRun.started_at < end,
                            (ClipMachineRun.stopped_at.is_(None))
                            | (ClipMachineRun.stopped_at > start))):
            seconds += max(0, (min(run.stopped_at or now, end) - max(run.started_at, start))
                           .total_seconds())
            runs += 1
        return {"month": f"{start:%Y-%m}", "runs": runs, "seconds": round(seconds),
                "usd": round(seconds / 3600 * hourly, 4)}

    return {"app": cfg["app"], **said, "hourly_usd": hourly,
            "idle_usd_month": float(cfg.get("idle_usd_month") or 0),
            "months": [month(this, now), month(last, this)]}


# --------------------------------------------------------------------------- #
# The admin page
# --------------------------------------------------------------------------- #
def _disk() -> dict:
    """What the clip folders hold, by kind."""
    out = {"recordings": 0, "playable": 0, "videos": 0}
    try:
        folders = [e.path for e in os.scandir(clips.CLIP_ROOT) if e.is_dir()]
        free = shutil.disk_usage(clips.CLIP_ROOT).free
    except OSError:
        return {**out, "free": None, "converting": 0}
    for folder in folders:
        for entry in os.scandir(folder):
            kind = ("recordings" if entry.name.endswith(".json.gz") else
                    "playable" if entry.name.endswith(".bundle.gz") else
                    "videos" if entry.name.endswith(".mp4") else None)
            try:
                out[kind] += entry.stat().st_size if kind else 0
            except (KeyError, FileNotFoundError):
                pass
    try:
        converting = len(os.listdir(os.path.join(clips.CLIP_ROOT, "queue")))
    except OSError:
        converting = 0
    return {**out, "free": free, "converting": converting}


def overview(s, now: datetime | None = None, days: int = 30) -> dict:
    from sqlalchemy import func

    from db.models import ClipPost, ClipRender, Player, PlayerClip

    now = now or utcnow()
    since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    count, players, size = s.query(
        func.count(PlayerClip.id), func.count(func.distinct(PlayerClip.player_id)),
        func.sum(PlayerClip.bytes)).one()
    custom = s.query(func.count(PlayerClip.id)).filter(PlayerClip.custom.is_(True)).scalar()

    per_day = {f"{since + timedelta(days=i):%Y-%m-%d}": {"clips": 0, "bytes": 0, "videos": 0}
               for i in range(days)}
    for day, n, b in (s.query(func.date(PlayerClip.created_at), func.count(PlayerClip.id),
                              func.sum(PlayerClip.bytes))
                      .filter(PlayerClip.created_at >= since)
                      .group_by(func.date(PlayerClip.created_at))):
        if str(day) in per_day:
            per_day[str(day)].update(clips=n, bytes=int(b or 0))
    for day, n in (s.query(func.date(ClipRender.finished_at), func.count(ClipRender.id))
                   .filter(ClipRender.finished_at >= since, ClipRender.status == "done")
                   .group_by(func.date(ClipRender.finished_at))):
        if str(day) in per_day:
            per_day[str(day)]["videos"] = n

    top = (s.query(Player.player_id, Player.player_name, func.count(PlayerClip.id),
                   func.sum(PlayerClip.bytes))
           .join(PlayerClip, PlayerClip.player_id == Player.player_id)
           .group_by(Player.player_id, Player.player_name)
           .order_by(func.count(PlayerClip.id).desc()).limit(10).all())
    statuses = dict(s.query(ClipRender.status, func.count(ClipRender.id)).group_by(ClipRender.status).all())
    reasons = dict(s.query(ClipRender.reason, func.count(ClipRender.id)).group_by(ClipRender.reason).all())
    average = (s.query(func.avg(ClipRender.seconds), func.avg(ClipRender.bytes))
               .filter(ClipRender.status == "done", ClipRender.finished_at >= since).one())
    recent = s.query(ClipRender).order_by(ClipRender.created_at.desc(), ClipRender.id.desc()).limit(20).all()
    names = dict(s.query(Player.player_id, Player.player_name)
                 .filter(Player.player_id.in_({r.player_id for r in recent})).all()) if recent else {}
    posts = dict(s.query(ClipPost.status, func.count(ClipPost.id)).group_by(ClipPost.status).all())

    def at(value):
        return value.isoformat() + "Z" if value else None

    return {
        "clips": {"total": count, "players": players, "bytes": int(size or 0), "custom": custom},
        "disk": _disk(),
        "days": [{"date": d, **v} for d, v in per_day.items()],
        "top_players": [{"player_id": p, "player_name": n, "clips": c, "bytes": int(b or 0)}
                        for p, n, c, b in top],
        "videos": {
            "enabled": switched_on(),
            "statuses": {k: statuses.get(k, 0) for k in
                         ("preparing", "queued", "rendering", "done", "failed")},
            "reasons": {k: reasons.get(k, 0) for k in ("post", "request", "tester")},
            "average_seconds": round(float(average[0]), 1) if average[0] is not None else None,
            "average_bytes": round(float(average[1])) if average[1] is not None else None,
            "recent": [{"id": r.id, "clip_id": r.clip_id, "player_id": r.player_id,
                        "player_name": names.get(r.player_id), "names": bool(r.names),
                        "reason": r.reason, "status": r.status, "tries": r.tries,
                        "created_at": at(r.created_at), "finished_at": at(r.finished_at),
                        "seconds": r.seconds, "bytes": r.bytes, "error": r.error}
                       for r in recent]},
        "posts": {k: posts.get(k, 0) for k in ("waiting", "matched", "sent", "expired", "failed")},
        "fly": machine_report(s, now),
    }


# --------------------------------------------------------------------------- #
# The regular pass
# --------------------------------------------------------------------------- #
_next_wake = _next_sync = _next_prune = _next_poster = datetime.min


def tick(s) -> list[dict]:
    """Everything but the Discord calls. Returns the messages to add videos to."""
    from db import clip_posters

    global _next_wake, _next_sync, _next_prune, _next_poster
    clips.expire_conversions()
    now = utcnow()
    if now >= _next_prune:
        _next_prune = now + timedelta(hours=1)
        clips.prune()
    cfg = config()
    if cfg is None:
        return []
    match_posts(s, now)
    queued = advance(s, now) + clips.waiting_conversions()
    if not queued and now >= _next_poster:
        _next_poster = now + timedelta(minutes=1)
        if clip_posters.due(s, now):
            # However many are waiting, one machine is enough: no person is.
            queued, _next_poster = 1, now + POSTER_WAKE
    if queued and now >= _next_wake:
        _next_wake = now + timedelta(seconds=30)
        for problem in wake(cfg, queued):
            print(f"clip videos: machine did not start: {problem}")
        _next_sync = min(_next_sync, now + timedelta(seconds=20))
    if now >= _next_sync:
        _next_sync = now + timedelta(minutes=15)
        try:
            if sync_machines(s, cfg, now):
                _next_sync = now + timedelta(minutes=1)
        except (OSError, ValueError, KeyError) as e:
            s.rollback()
            print(f"clip videos: could not read the machines: {type(e).__name__}: {e}")
    todo = deliverable(s, now)
    clean_up(s)
    return todo
