"""Player clips: where they live, what may be stored, and who may open them.

The plugin's recorder uploads what the game drew around the player as rows of
numbers (gzipped JSON, usually under 100 KB). That file is all we keep. Only
when the owner opens a clip is it turned into something the browser can play,
on the dev box, and that much larger result is thrown away again when nobody
watches it (``scripts/convert_player_clips.py``).

Files, under ``CLIP_ROOT``::

    queue/{clip id}                 waiting to be converted; holds the player id
    {player id}/{clip id}.json.gz   the recording
    {player id}/{clip id}.bundle.gz the playable version
    {player id}/{clip id}.json      what the converter said about it
    {player id}/{clip id}.mp4       a video, if one was made (``db.clip_videos``)
    {player id}/{clip id}.group.*   the same three with names and chat, briefly

**The recording and the .group files are never served.** They hold nearby
players' names and chat, which only the player's own clan may ever see; the
converter leaves them out of the ordinary playable version. ``CLIP_ROOT`` itself is closed to other accounts on
the box (mode 2770), and the folders inside are open so that the intake API,
the web API and the converter, which run as two different users, can all
remove each other's files.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import zlib
from datetime import datetime, timezone

CLIP_ROOT = os.getenv("PLAYER_CLIPS_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "player_clips")

MAX_UPLOAD_BYTES = 4 * 1024 * 1024
#: The converter refuses anything that unpacks to more than this.
MAX_UNPACKED_BYTES = 40_000_000
#: Clips a player asked for. A new one is refused at the limit, never swapped
#: for an old one: they chose to keep those.
MAX_CUSTOM = 25
#: Clips made by themselves. The oldest make room for new ones.
MAX_AUTOMATIC = 200
MAX_AUTOMATIC_BYTES = 60 * 1024 * 1024
#: Stop taking clips long before they could fill the disk the database is on.
MIN_FREE_BYTES = 20 * 1024 ** 3
#: Clips waiting for the converter: for one user, and altogether.
MAX_WAITING_USER, MAX_WAITING = 3, 40

CLIP_ID = re.compile(r"\d{14}-[0-9a-f]{8}")
_HEAD_BYTES = 20_000


class ClipError(Exception):
    """A refusal, worded for the player."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #
def player_dir(player_id: int) -> str:
    return os.path.join(CLIP_ROOT, str(int(player_id)))


def clip_path(player_id: int, clip_id: str, suffix: str) -> str:
    if not CLIP_ID.fullmatch(clip_id):
        raise ValueError("not a clip id")
    return os.path.join(player_dir(player_id), clip_id + suffix)


def _queue_path(clip_id: str, group: bool = False) -> str:
    if not CLIP_ID.fullmatch(clip_id):
        raise ValueError("not a clip id")
    return os.path.join(CLIP_ROOT, "queue", clip_id + (".group" if group else ""))


def _open_dir(path: str) -> None:
    """A folder both service accounts can write in, whatever the umask."""
    if not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)
        os.chmod(path, 0o777)


def _write(path: str, data: bytes) -> None:
    part = path + ".part"
    with open(part, "wb") as f:
        f.write(data)
    os.replace(part, path)


def delete_files(player_id: int, clip_id: str) -> None:
    kinds = [group + kind for group in ("", ".group") for kind in (".bundle.gz", ".json", ".mp4")]
    for path in (_queue_path(clip_id), _queue_path(clip_id, group=True),
                 *(clip_path(player_id, clip_id, kind) for kind in (".json.gz", *kinds))):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------- #
# Upload
# --------------------------------------------------------------------------- #
def read_head(data: bytes) -> dict:
    """What an upload says about itself; :class:`ClipError` if it is no clip.

    The bytes come from anyone who knows an account hash. They are unpacked a
    piece at a time and only the start is kept, so a small file that unpacks
    to gigabytes costs nothing.
    """
    bad = ClipError(422, "invalid_clip", "The clip could not be read.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ClipError(413, "too_large", "The clip is too large.")
    unpack, head, total, rest = zlib.decompressobj(31), b"", 0, data
    try:
        while not unpack.eof:
            piece = unpack.decompress(rest, 1 << 20)
            rest = unpack.unconsumed_tail
            if not piece and not rest and not unpack.eof:
                raise bad  # cut short
            total += len(piece)
            if total > MAX_UNPACKED_BYTES:
                raise ClipError(413, "too_large", "The clip is too large.")
            if len(head) < _HEAD_BYTES:
                head += piece[:_HEAD_BYTES - len(head)]
    except zlib.error:
        raise bad from None

    text = head.decode("utf-8", "replace")
    try:
        if not text.startswith('{"v":'):
            raise ValueError
        at = text.index('"moments":') + len('"moments":')
        found = json.JSONDecoder().raw_decode(text, at)[0]
        moments = [[str(kind)[:40], str(name).replace(" ", " ")[:120], str(guid)[:120]]
                   for kind, name, guid, _ms in found[:20]]
        span = [int(re.search(rf'"{key}":(\d{{1,7}})\b', text).group(1)) for key in ("before", "after")]
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise bad from None
    return {"moments": moments, "seconds": min(600, round(sum(span) / 1000))}


def store_clip(s, player, data: bytes, *, custom: bool, now: datetime | None = None):
    """Keep an uploaded clip for the account's owner. Commits.

    An account nobody has claimed has no one who could open its clips, and
    whoever claimed it later must not be handed them, so those are refused.
    """
    from db.models import PlayerClip

    if player.user_id is None:
        raise ClipError(403, "unclaimed", "Claim your account on droptracker.io to save clips.")
    head = read_head(data)
    mine = (s.query(PlayerClip).filter(PlayerClip.player_id == player.player_id)
            .order_by(PlayerClip.created_at.desc(), PlayerClip.id.desc()).all())
    custom = bool(custom) or not head["moments"]
    if custom and sum(1 for c in mine if c.custom) >= MAX_CUSTOM:
        raise ClipError(409, "custom_limit", f"You have {MAX_CUSTOM} saved clips. "
                                             "Delete one on droptracker.io to make room.")
    _open_dir(CLIP_ROOT)
    if shutil.disk_usage(CLIP_ROOT).free < MIN_FREE_BYTES:
        raise ClipError(503, "storage_full", "The server has no room for clips right now.")

    drop = []
    if not custom:
        kept, size = 1, len(data)
        for c in (c for c in mine if not c.custom):
            kept, size = kept + 1, size + (c.bytes or 0)
            if kept > MAX_AUTOMATIC or size > MAX_AUTOMATIC_BYTES:
                drop.append(c)

    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    clip = PlayerClip(
        id=f"{now:%Y%m%d%H%M%S}-{secrets.token_hex(4)}", player_id=player.player_id,
        user_id=player.user_id, custom=custom,
        moments=json.dumps(head["moments"], ensure_ascii=False),
        guid=next((m[2] for m in head["moments"] if m[2]), None),
        seconds=head["seconds"], bytes=len(data), created_at=now)
    clip_id, gone = clip.id, [(c.player_id, c.id) for c in drop]
    _open_dir(player_dir(player.player_id))
    _write(clip_path(player.player_id, clip_id, ".json.gz"), data)
    try:
        s.add(clip)
        for c in drop:
            s.delete(c)
        s.commit()
    except Exception:
        s.rollback()
        delete_files(player.player_id, clip_id)
        raise
    for player_id, old in gone:
        delete_files(player_id, old)
    return clip_id


# --------------------------------------------------------------------------- #
# Reading them back
# --------------------------------------------------------------------------- #
def owned_clip(s, user_id: int, clip_id: str):
    """The clip, if this user made it and still owns the account. Else None."""
    from db.models import Player, PlayerClip

    if not CLIP_ID.fullmatch(clip_id):
        return None
    return (s.query(PlayerClip).join(Player, Player.player_id == PlayerClip.player_id)
            .filter(PlayerClip.id == clip_id, PlayerClip.user_id == user_id,
                    Player.user_id == user_id).first())


def clip_state(player_id: int, clip_id: str, group: bool = False) -> dict:
    """``ready`` to play (from ``start`` ms), ``waiting``, ``failed`` or just ``stored``.

    ``group`` asks about the version with names, which no route may serve.
    """
    kind = ".group" if group else ""
    try:
        with open(clip_path(player_id, clip_id, kind + ".json"), encoding="utf-8") as f:
            said = json.load(f)
    except (OSError, ValueError):
        said = {}
    if "error" not in said and os.path.isfile(clip_path(player_id, clip_id, kind + ".bundle.gz")):
        return {"state": "ready", "start": int(said.get("from") or 0), "error": None,
                "moments": said.get("moments") or []}
    if os.path.exists(_queue_path(clip_id, group)):
        return {"state": "waiting", "start": 0, "error": None}
    if "error" in said:
        return {"state": "failed", "start": 0, "error": str(said["error"]),
                "retry": bool(said.get("retry"))}
    return {"state": "stored", "start": 0, "error": None}


def queue_conversion(player_id: int, clip_id: str, group: bool = False) -> None:
    """Ask the converter for the playable version, unless it is there or asked for."""
    if clip_state(player_id, clip_id, group)["state"] in ("ready", "waiting"):
        return
    _open_dir(os.path.join(CLIP_ROOT, "queue"))
    try:
        os.unlink(clip_path(player_id, clip_id, (".group" if group else "") + ".json"))
    except FileNotFoundError:
        pass
    # Written beside the queue and moved in: the converter takes what it sees.
    path = _queue_path(clip_id, group)
    part = os.path.join(CLIP_ROOT, os.path.basename(path) + ".part")
    with open(part, "w", encoding="ascii") as f:
        f.write(str(player_id))
    os.replace(part, path)


def request_conversion(s, clip) -> dict:
    """Make sure the clip is playable or on its way there. Returns its state.

    A clip the converter could not read stays failed; one that failed because
    the converter was away gets another go.
    """
    from db.models import PlayerClip

    state = clip_state(clip.player_id, clip.id)
    if state["state"] in ("ready", "waiting") or state["state"] == "failed" and not state["retry"]:
        return state
    queue = os.path.join(CLIP_ROOT, "queue")
    _open_dir(queue)
    waiting = {name for name in os.listdir(queue) if CLIP_ID.fullmatch(name)}
    mine = 0
    if waiting:
        mine = (s.query(PlayerClip).filter(PlayerClip.id.in_(waiting),
                                           PlayerClip.user_id == clip.user_id).count())
    if mine >= MAX_WAITING_USER or len(waiting) >= MAX_WAITING:
        raise ClipError(429, "busy", "Other clips are being prepared. Try again in a minute.")
    queue_conversion(clip.player_id, clip.id)
    return {"state": "waiting", "start": 0, "error": None}
