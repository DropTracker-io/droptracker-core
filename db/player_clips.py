"""Player clips: where they live, what may be stored, and who may open them.

The plugin's recorder uploads what the game drew around the player as rows of
numbers (gzipped JSON, usually under 100 KB). That file is all we keep. Only
when the owner opens a clip is it turned into something the browser can play, on the
rented machines that also make the videos (``db.clip_videos`` starts them), and
that much larger result is thrown away again when nobody watches it.

Files, under ``CLIP_ROOT``::

    queue/{clip id}                 waiting to be converted; holds the player id
    claims/{clip id}                a machine is on it; holds how many have been
    {player id}/{clip id}.json.gz   the recording
    {player id}/{clip id}.bundle.gz the playable version
    {player id}/{clip id}.json      what the converter said about it
    {player id}/{clip id}.mp4       a video, if one was made (``db.clip_videos``)
    {player id}/{clip id}.group.*   the same three with names and chat, briefly

**The recording and the .group files are never served.** They hold nearby
players' names and chat, which only the player's own clan may ever see; the
converter leaves them out of the ordinary playable version. ``CLIP_ROOT`` itself is closed to other accounts on
the box (mode 2770), and the folders inside are open so that the intake API,
the web API and the core bot, which run as two different users, can all remove
each other's files.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import secrets
import shutil
import time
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

#: What a converter may send back. A clip that crosses two maps (a death and
#: where the player woke up) in a busy place comes to 19 MB, so there is room
#: to spare. nginx takes 64 MB on /clip-render/ and 16 MB elsewhere, and
#: api/__init__.py lets the intake API read that much.
MAX_BUNDLE_BYTES = 60_000_000
#: A machine silent for this long has lost the clip, and how many may try.
CLAIM_SECONDS, MAX_CLAIMS = 6 * 60, 2
#: Nobody waits longer than this for a machine to take a clip.
QUEUE_SECONDS = 20 * 60
#: A playable clip or video nobody has opened for this long is deleted (the
#: recording stays). Group files go once posted; theirs is for ones left behind.
KEEP_DAYS, KEEP_GROUP_DAYS = 7, 1
KEEP_BYTES = 5 * 1024 ** 3

CLIP_ID = re.compile(r"\d{14}-[0-9a-f]{8}")
_CONVERSION = re.compile(r"(\d{14}-[0-9a-f]{8})(\.group)?")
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


def _claim_path(name: str) -> str:
    if not _CONVERSION.fullmatch(name):
        raise ValueError("not a conversion")
    return os.path.join(CLIP_ROOT, "claims", name)


def _open_dir(path: str) -> None:
    """A folder both service accounts can write in, whatever the umask."""
    if not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)
        os.chmod(path, 0o777)


def _write(path: str, data: bytes) -> None:
    part = path + ".part"
    with open(part, "wb") as f:
        f.write(data)
    # Open to both service accounts, like the folders: the web API marks a file
    # as watched, and may not be the one that wrote it. CLIP_ROOT keeps others out.
    os.chmod(part, 0o666)
    os.replace(part, path)


def watched(path: str) -> None:
    """Marks a prepared file as just watched, so it is kept a while longer.

    A file another account wrote before files were opened up cannot be marked.
    That must not stop its owner from watching it; it is only pruned sooner.
    """
    try:
        os.utime(path)
    except PermissionError:
        pass


def delete_files(player_id: int, clip_id: str) -> None:
    kinds = [group + kind for group in ("", ".group") for kind in (".bundle.gz", ".json", ".mp4")]
    for path in (_queue_path(clip_id), _queue_path(clip_id, group=True),
                 _claim_path(clip_id), _claim_path(clip_id + ".group"),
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


# --------------------------------------------------------------------------- #
# Making them playable: the machines ask for a clip and send the result back
# --------------------------------------------------------------------------- #
def _queued() -> list[tuple[float, str]]:
    """``(since, name)`` of every conversion asked for, oldest first."""
    found = []
    try:
        entries = list(os.scandir(os.path.join(CLIP_ROOT, "queue")))
    except FileNotFoundError:
        return []
    for entry in entries:
        try:
            if _CONVERSION.fullmatch(entry.name):
                found.append((entry.stat().st_mtime, entry.name))
        except FileNotFoundError:
            pass
    return sorted(found)


def _claimed_since(name: str) -> float | None:
    try:
        return os.stat(_claim_path(name)).st_mtime
    except FileNotFoundError:
        return None


def _asked_by(name: str) -> int | None:
    """The player whose clip it is, or None when it is no longer asked for."""
    try:
        with open(os.path.join(CLIP_ROOT, "queue", name), encoding="ascii") as f:
            return int(f.read())
    except (FileNotFoundError, ValueError):
        return None


def waiting_conversions(now: float | None = None) -> int:
    """How many clips no machine is working on."""
    now = now or time.time()
    return sum(1 for _, name in _queued() if now - (_claimed_since(name) or 0) > CLAIM_SECONDS)


def take_conversion(now: float | None = None) -> dict | None:
    """The next clip for a machine to make playable, oldest first."""
    now = now or time.time()
    _open_dir(os.path.join(CLIP_ROOT, "claims"))
    for _, name in _queued():
        claim, tries = _claim_path(name), 1
        since = _claimed_since(name)
        if since is not None:
            if now - since <= CLAIM_SECONDS:
                continue
            # Moved away first, so only one of two machines gets it.
            old = f"{claim}.{secrets.token_hex(4)}"
            try:
                os.rename(claim, old)
                with open(old, encoding="ascii") as f:
                    tries = int(f.read() or 1) + 1
                os.unlink(old)
            except (FileNotFoundError, ValueError):
                continue
        if tries > MAX_CLAIMS:
            fail_conversion(name, "the converter never answered", retry=True)
            continue
        try:
            with open(claim, "x", encoding="ascii") as f:
                f.write(str(tries))
        except FileExistsError:
            continue
        match = _CONVERSION.fullmatch(name)
        player_id = _asked_by(name)
        if player_id is None or not os.path.isfile(clip_path(player_id, match[1], ".json.gz")):
            _settle(name)  # Deleted while it waited.
            continue
        return {"id": name, "group": bool(match[2]), "max_bytes": MAX_BUNDLE_BYTES}
    return None


def conversion_source(name: str) -> str | None:
    """The recording, for the machine that is working on it."""
    match = _CONVERSION.fullmatch(name)
    player_id = _asked_by(name) if match and _claimed_since(name) else None
    if player_id is None:
        return None
    path = clip_path(player_id, match[1], ".json.gz")
    return path if os.path.isfile(path) else None


def _settle(name: str) -> None:
    for path in (os.path.join(CLIP_ROOT, "queue", name), _claim_path(name)):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def _moments(source: str) -> list:
    """The clip's own list, ``[type, name, guid, ms]`` each: the start of the file."""
    try:
        with gzip.open(source) as f:
            text = f.read(200_000).decode("utf-8", "ignore")
        at = text.index('"moments":') + len('"moments":')
        return json.JSONDecoder().raw_decode(text, at)[0][:20]
    except (OSError, EOFError, ValueError, TypeError, zlib.error):
        return []


def finish_conversion(name: str, bundle: bytes, start: int) -> None:
    """Keep the playable file a machine sent. :class:`ClipError` if refused."""
    source = conversion_source(name)
    if source is None:
        raise ClipError(404, "gone", "No such job.")
    if len(bundle) > MAX_BUNDLE_BYTES:
        raise ClipError(413, "too_large", "The clip is too large.")
    if bundle[:2] != b"\x1f\x8b":
        raise ClipError(422, "not_a_clip", "That is not a playable clip.")
    made = os.path.join(os.path.dirname(source), name)
    _write(made + ".bundle.gz", bundle)
    _write(made + ".json", json.dumps({"from": max(0, int(start)), "moments": _moments(source)}).encode())
    _settle(name)


def fail_conversion(name: str, error: str, *, retry: bool) -> None:
    """Note that a clip could not be made playable. ``retry``: not its fault."""
    player_id = _asked_by(name)
    if player_id is not None and os.path.isdir(player_dir(player_id)):
        _write(os.path.join(player_dir(player_id), name + ".json"),
               json.dumps({"error": error[:300], "retry": retry}).encode())
    _settle(name)


def expire_conversions(now: float | None = None) -> None:
    """Let go of clips no machine came for, so the page can offer another try."""
    now = now or time.time()
    for since, name in _queued():
        if now - since > QUEUE_SECONDS and _claimed_since(name) is None:
            fail_conversion(name, "the converter could not be reached", retry=True)


def prune(now: float | None = None) -> None:
    """Delete what can be made again: playable clips and videos nobody opens."""
    now, found = now or time.time(), []
    try:
        folders = [e.path for e in os.scandir(CLIP_ROOT) if e.is_dir() and e.name.lstrip("-").isdigit()]
    except FileNotFoundError:
        return
    for folder in folders:
        for entry in os.scandir(folder):
            if entry.name.endswith((".bundle.gz", ".mp4")):
                try:
                    stat = entry.stat()
                except FileNotFoundError:
                    continue
                found.append((stat.st_mtime, stat.st_size, entry.path))
    total = 0
    for watched, size, path in sorted(found, reverse=True):
        total += size
        days = KEEP_GROUP_DAYS if ".group." in os.path.basename(path) else KEEP_DAYS
        if now - watched > days * 86400 or total > KEEP_BYTES:
            for gone in (path, path.replace(".bundle.gz", ".json") if path.endswith(".bundle.gz") else path):
                try:
                    os.unlink(gone)
                except FileNotFoundError:
                    pass
