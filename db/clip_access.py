"""Who may save clips and who may open them, with or without a website account.

**Saving.** Whoever claimed the account, as before. A player nobody has claimed
may save clips too, as long as they are in a clan's group. Those clips have no
owner (``PlayerClip.user_id`` is NULL).

**Opening.** The owner signs in on the website. Without signing in, the plugin
asks for a link with the character's name and account hash
(``POST /player/clips/link``). The link holds a random code that works once and
for a few minutes; the website trades it for a session that opens this one
account's clips and nothing else. The hash itself never goes into an address:
it never changes, and addresses end up in histories and logs.

**From a Discord post.** A video posted to a clan's Discord comes with a link
to the viewer (:func:`share_key`). Whoever has the link may watch that one
clip, the version without other players' names and chat, and nothing else:
no list, no video file, no deleting. The link lasts as long as the clip.

A clip without an owner stays that way when somebody claims the account later.
They did not make it, so it is not in their list; the game account's own link
still opens it.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets

from sqlalchemy import and_, false, or_

from db import player_clips as clips

CODE_SECONDS, GUEST_SECONDS = 5 * 60, 12 * 3600
COOKIE = "dt_clips"
_CODE, _GUEST = "cliplink:{}", "clipguest:{}"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,60}")

NOT_SAVED = ("Clips are saved for claimed accounts and for members of a clan on the DropTracker. "
             "Claim your account on droptracker.io to save yours.")


def in_group(s, player_id: int) -> bool:
    """Whether the player is in a clan's group, not only the ones everyone is in."""
    from db.clip_videos import SHARED_GROUPS
    from db.models.associations import user_group_association as member

    return s.query(member.c.group_id).filter(
        member.c.player_id == player_id, member.c.group_id.notin_(SHARED_GROUPS)).first() is not None


def may_save(s, player) -> bool:
    return player.user_id is not None or in_group(s, player.player_id)


def visible(user_id: int | None, guest: int | None):
    """The clips they may open, for a query that joins ``Player``.

    A clip made for an earlier owner of the account is nobody's to open.
    """
    from db.models import Player, PlayerClip

    mine = false() if user_id is None else and_(
        PlayerClip.user_id == user_id, Player.user_id == user_id)
    linked = false() if guest is None else and_(
        PlayerClip.player_id == guest,
        or_(PlayerClip.user_id.is_(None), PlayerClip.user_id == Player.user_id))
    return or_(mine, linked)


def find_clip(s, user_id: int | None, guest: int | None, clip_id: str):
    from db.models import Player, PlayerClip

    if not clips.CLIP_ID.fullmatch(clip_id):
        return None
    return (s.query(PlayerClip).join(Player, Player.player_id == PlayerClip.player_id)
            .filter(PlayerClip.id == clip_id, visible(user_id, guest)).first())


def may_delete(clip, user_id: int | None) -> bool:
    """A claimed account's clips are only deleted by its owner, signed in."""
    return clip.user_id is None or clip.user_id == user_id


# --------------------------------------------------------------------------- #
# The link (Redis only: nothing of it needs to last)
# --------------------------------------------------------------------------- #
def _key(kind: str, secret: str) -> str:
    return kind.format(hashlib.sha256(secret.encode()).hexdigest())


def issue_code(rc, player_id: int) -> str:
    code = secrets.token_urlsafe(24)
    rc.set(_key(_CODE, code), str(int(player_id)), ex=CODE_SECONDS)
    return code


def redeem(rc, code) -> str | None:
    """A session for the code's account, or None. A code works once."""
    if not isinstance(code, str) or not _TOKEN.fullmatch(code):
        return None
    key = _key(_CODE, code)
    pipe = rc.pipeline(transaction=True)
    pipe.get(key)
    pipe.delete(key)
    player_id = pipe.execute()[0]
    if player_id is None:
        return None
    token = secrets.token_urlsafe(32)
    rc.set(_key(_GUEST, token), str(int(player_id)), ex=GUEST_SECONDS)
    return token


def guest_player(rc, token) -> int | None:
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return None
    player_id = rc.get(_key(_GUEST, token))
    return None if player_id is None else int(player_id)


# --------------------------------------------------------------------------- #
# The link in a Discord post
# --------------------------------------------------------------------------- #
_SHARE = re.compile(r"[A-Za-z0-9_-]{22}")


def _share_secret() -> bytes:
    """What the links are signed with. Made the first time, then kept beside
    the clips, where both service accounts read it and nobody else does."""
    path = os.path.join(clips.CLIP_ROOT, "share.key")
    for _ in range(2):
        try:
            with open(path, "rb") as f:
                secret = f.read()
            if len(secret) >= 32:
                return secret
        except FileNotFoundError:
            pass
        clips._open_dir(clips.CLIP_ROOT)
        part = f"{path}.{os.getpid()}.part"
        with open(part, "wb") as f:
            f.write(secrets.token_bytes(32))
        # The bots make it and the Web API reads it, and they share no group.
        # CLIP_ROOT keeps other accounts out.
        os.chmod(part, 0o644)
        try:
            os.link(part, path)  # Never over one that another process just made.
        except FileExistsError:
            pass
        finally:
            os.unlink(part)
    raise OSError("the key for clip links cannot be read")


def share_key(clip_id: str) -> str:
    """The second half of a clip's link. Cannot be guessed from the id."""
    if not clips.CLIP_ID.fullmatch(clip_id):
        raise ValueError("not a clip id")
    signed = hmac.new(_share_secret(), b"clipshare:" + clip_id.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(signed)[:22].decode()


def shared_clip(s, clip_id: str, key):
    """The clip a link is for, or None."""
    from db.models import PlayerClip

    if (not isinstance(key, str) or not _SHARE.fullmatch(key) or not isinstance(clip_id, str)
            or not clips.CLIP_ID.fullmatch(clip_id)):
        return None
    if not hmac.compare_digest(key, share_key(clip_id)):
        return None
    return s.get(PlayerClip, clip_id)
