"""Preview pictures of recorder clips, for the "My clips" page.

A clip is a recording, not a video, so there is no picture to cut out of it:
one has to be drawn. The rented machines that make clips playable
(``db.clip_videos``) draw it as well. Our own server only keeps the result, a
small JPEG next to the recording.

Every clip starts out as ``wanted`` (``PlayerClip.poster``), which also covers
the ones uploaded before there were pictures. The newest goes first, and only
when the machine has nothing else to do: people wait for the other jobs.

The picture is made without nearby players' names and chat, like the version
the owner watches, and only the owner (and site staff) can load it.

``render.json`` needs ``"posters": true``. Turn it on only once the machines
run a worker that asks for these jobs (``/clip-render/next?poster=1``): an older
one would be started again and again and leave them lying.
"""
from __future__ import annotations

import gzip
import os
import re
import zlib
from datetime import datetime, timedelta

from db import clip_videos
from db import player_clips as clips

KIND = ".jpg"
MAX_BYTES = 300_000
#: A machine silent for this long has lost the clip, and how many may try.
STUCK, MAX_TRIES = timedelta(minutes=6), 2
#: New clips are left for a while, so one start of a machine does several.
WAIT = timedelta(minutes=5)


def switched_on() -> bool:
    return clip_videos.switched_on() and bool((clip_videos.config() or {}).get("posters"))


def poster_path(player_id: int, clip_id: str) -> str:
    return clips.clip_path(player_id, clip_id, KIND)


def state(clip) -> str:
    """What the page is told: ``ready``, ``waiting`` or ``none``."""
    if clip.poster == "done":
        return "ready"
    return "waiting" if clip.poster in ("wanted", "making") and switched_on() else "none"


def picture_at(source: str) -> int:
    """Which moment to draw, in ms from the start of the recording.

    Just after the first thing that was submitted, when the loot has landed. A
    clip made with the button or hotkey is about what had just happened, and a
    longer recording is drawn from its middle.
    """
    try:
        with gzip.open(source) as f:
            text = f.read(200_000).decode("utf-8", "ignore")
        before, after = (int(re.search(rf'"{key}":(\d{{1,7}})\b', text)[1]) for key in ("before", "after"))
    except (OSError, EOFError, TypeError, zlib.error):
        return 0
    try:
        first = int(clips._moments(source)[0][3])
        return max(0, min(before + first + 600, before + after))
    except (IndexError, TypeError, ValueError):
        return before if before > 1000 else (before + after) // 2


def _clips(s):
    from db.models import PlayerClip

    return PlayerClip, s.query(PlayerClip)


def due(s, now: datetime | None = None) -> bool:
    """Whether a machine should be started for pictures."""
    if not switched_on():
        return False
    now = now or clip_videos.utcnow()
    PlayerClip, q = _clips(s)
    _take_back(s, now)
    return q.filter(PlayerClip.poster == "wanted",
                    PlayerClip.created_at <= now - WAIT).first() is not None


def _take_back(s, now: datetime) -> None:
    """Clips whose machine never answered go back in line, or are given up. Commits."""
    PlayerClip, q = _clips(s)
    lost = q.filter(PlayerClip.poster == "making", PlayerClip.poster_at < now - STUCK)
    lost.filter(PlayerClip.poster_tries >= MAX_TRIES).update(
        {"poster": "failed"}, synchronize_session=False)
    lost.update({"poster": "wanted"}, synchronize_session=False)
    s.commit()


def claim(s, now: datetime | None = None) -> dict | None:
    """The next clip to draw, newest first. Commits."""
    if not switched_on():
        return None
    now = now or clip_videos.utcnow()
    _take_back(s, now)
    PlayerClip, q = _clips(s)
    clip = (q.filter(PlayerClip.poster == "wanted")
            .order_by(PlayerClip.created_at.desc(), PlayerClip.id.desc())
            .with_for_update(skip_locked=True).populate_existing().first())
    if clip is None:
        s.rollback()
        return None
    clip.poster, clip.poster_at, clip.poster_tries = "making", now, clip.poster_tries + 1
    clip_id, recording = clip.id, clips.clip_path(clip.player_id, clip.id, ".json.gz")
    s.commit()
    return {"id": clip_id, "at": picture_at(recording), "max_bytes": MAX_BYTES}


def _making(s, clip_id: str):
    PlayerClip, q = _clips(s)
    if not clips.CLIP_ID.fullmatch(clip_id):
        return None
    return q.filter(PlayerClip.id == clip_id, PlayerClip.poster == "making").first()


def source(s, clip_id: str) -> str | None:
    """The recording, for the machine that is working on it."""
    clip = _making(s, clip_id)
    path = clip and clips.clip_path(clip.player_id, clip_id, ".json.gz")
    return path if path and os.path.isfile(path) else None


def _settle(s, clip_id: str, now: datetime, **change) -> bool:
    PlayerClip, q = _clips(s)
    changed = (q.filter(PlayerClip.id == clip_id, PlayerClip.poster == "making")
               .update({"poster_at": now, **change}, synchronize_session=False))
    s.commit()
    return bool(changed)


def finish(s, clip_id: str, picture: bytes, now: datetime | None = None) -> None:
    """Keep a machine's picture. Commits. :class:`ClipError` when it is refused."""
    clip = _making(s, clip_id)
    if clip is None:
        raise clips.ClipError(404, "gone", "No such job.")
    if len(picture) > MAX_BYTES:
        raise clips.ClipError(413, "too_large", "The picture is too large.")
    if picture[:3] != b"\xff\xd8\xff":
        raise clips.ClipError(422, "not_jpeg", "That is not a JPEG.")
    path = poster_path(clip.player_id, clip_id)
    clips._write(path, picture)
    if not _settle(s, clip_id, now or clip_videos.utcnow(), poster="done"):
        # Its owner deleted the clip in the meantime.
        clip_videos._unlink(path)
        raise clips.ClipError(404, "gone", "No such job.")


def failed(s, clip_id: str, now: datetime | None = None) -> None:
    """It did not work: once more, then the page shows the clip without one."""
    clip = _making(s, clip_id)
    if clip is not None:
        _settle(s, clip_id, now or clip_videos.utcnow(),
                poster="failed" if clip.poster_tries >= MAX_TRIES else "wanted")
