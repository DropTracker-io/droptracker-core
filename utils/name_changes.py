"""Name changes the plugin proves, and what follows from them.

A submission carries the account hash and the name the game shows right now.
When the hash already belongs to a row stored under another name, the account
was renamed, and we know it the moment the player's next submission lands.
Wise Old Man learns of a rename only when someone submits it there and its
review approves it, which takes hours to days and for some accounts never
happens by itself (a pending change with ``total_level_too_low`` waits for a
moderator).

Until then WOM's record of the account still carries the old name. The clan
roster sync used to copy that name back over ours as "authoritative", the next
submission renamed the row again, and so on: 75 accounts flipped between two
names, up to 62 times each, in the first 17 days ``player_name_changes``
existed. While the row sat on its old name the roster's entry for the new one
matched nobody, so a second row was minted for it and both showed as members.

Three things live here:

* ``note_plugin_rename``: remembers that a row's current name came from the
  plugin, and which names it left (Redis hash ``rsn:plugin_confirmed``).
* ``wom_name_is_stale`` / ``name_left_by``: let the roster sync tell "WOM has
  not caught up" from "WOM knows something newer".
* the queue to WOM (``wom:namechange:queue``): each proven rename is submitted
  to ``POST /names`` so WOM's own review starts at once.

Only a rename WOM can vouch for counts: the submitted name has to resolve
there, which means it is on the hiscores. A name that does not resolve is not
proof of a rename. The same account hash also submits for a character whose
name is not on the hiscores (a Hardcore Worlds character arriving as a
main-world submission), and adopting such a name on the hash alone flipped
rows between the two (tried and removed, 2026-12-25).

Identity is untouched: the WOM id stays the account's identity and nothing
here moves one. Only the display name follows the plugin.

Everything fails open. If Redis is away the guard answers "not stale" and the
sync behaves as it did before.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone

from utils.rsn import normalize_player_display_equivalence as _fold

logger = logging.getLogger(__name__)

CONFIRMED_KEY = "rsn:plugin_confirmed"      # player_id -> json {name, at, left: {fold: at}}
LEFT_KEY = "rsn:left"                        # fold(old name) -> json {player_id, at}
WOM_QUEUE_KEY = "wom:namechange:queue"       # "old\x1fnew" -> json {queued, attempts, next}
WOM_SENT_PREFIX = "wom:namechange:sent:"     # + fold(old)>fold(new), 7 days

_MAX_LEFT = 12
_SENT_TTL = 7 * 86400
_MAX_ATTEMPTS = 6
_RETRY_SECONDS = 900
# A rename nobody sent within this long is old news: WOM's own users have
# usually submitted it by then, and the queue must not burst when sending is
# switched on after a while off.
_MAX_QUEUE_AGE = 3 * 86400
_RSN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,11}$")
# What the plugin sends when it has no name to send.
_NOT_NAMES = {"unknown", "null", "none", "undefined"}


def valid_rsn(name) -> bool:
    """Whether ``name`` can be a real in-game display name."""
    if not isinstance(name, str):
        return False
    name = name.strip()
    return bool(_RSN_RE.match(name)) and name.lower() not in _NOT_NAMES


def _redis(r=None):
    if r is not None:
        return r
    from utils.redis import redis_client

    return redis_client.client


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _loads(raw) -> dict:
    try:
        data = json.loads(_text(raw)) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _epoch(value) -> float | None:
    """A datetime (naive = UTC) or number as epoch seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return None


def note_plugin_rename(player_id, old_name, new_name, *, r=None, now=None,
                       report_to_wom: bool = True) -> bool:
    """Record that ``player_id`` went from ``old_name`` to ``new_name`` on the
    word of a hash-authed submission. Never raises."""
    try:
        if player_id is None or not old_name or not new_name:
            return False
        if _fold(old_name) == _fold(new_name):
            return False
        conn = _redis(r)
        now = float(now if now is not None else time.time())
        pid = str(int(player_id))
        state = _loads(conn.hget(CONFIRMED_KEY, pid))
        left = state.get("left") if isinstance(state.get("left"), dict) else {}
        left[_fold(old_name)] = now
        # The name it holds now is no longer one it has left.
        left.pop(_fold(new_name), None)
        if len(left) > _MAX_LEFT:
            for key in sorted(left, key=left.get)[: len(left) - _MAX_LEFT]:
                left.pop(key, None)
        conn.hset(CONFIRMED_KEY, pid, json.dumps({"name": str(new_name), "at": now, "left": left}))
        conn.hset(LEFT_KEY, _fold(old_name), json.dumps({"player_id": int(player_id), "at": now}))
        conn.hdel(LEFT_KEY, _fold(new_name))
        if report_to_wom and valid_rsn(str(old_name)) and valid_rsn(str(new_name)):
            queue_for_wom(old_name, new_name, r=conn, now=now)
        return True
    except Exception as e:
        logger.debug("note_plugin_rename failed for %s: %s", player_id, e)
        return False


NOT_LIVE_PREFIX = "rsn:notlive:"             # + player_id:fold(name), 30 min
_NOT_LIVE_TTL = 1800
# A scrape this recent is the hiscores answering for the name right now.
_FRESH_SCRAPE_SECONDS = 300


async def submitted_name_is_live(player, submitted_name, wom_scraped_at, request_update,
                                 *, r=None, now=None) -> bool:
    """Whether a hash-matched row should take ``submitted_name``.

    The plugin does not always send the name the account has now. When the
    local player is not loaded (login, world hop) it sends the name it cached,
    which after a rename is the old one, and WOM still resolves that name
    until it approves the change. Taking it renamed rows back and forth.

    The hiscores answer only for a name somebody holds. So the submitted name
    is live when WOM has scraped it since this row took its current name, or
    in the last few minutes. Otherwise WOM is asked to scrape it now
    (``request_update(name) -> bool``), and a name the hiscores no longer know
    is remembered as not live for half an hour so repeats cost nothing.
    """
    try:
        conn = _redis(r)
        now = float(now if now is not None else time.time())
        scraped = _epoch(wom_scraped_at)
        if scraped is not None and now - scraped <= _FRESH_SCRAPE_SECONDS:
            return True
        pid = str(int(player.player_id))
        state = _loads(conn.hget(CONFIRMED_KEY, pid))
        stored = getattr(player, "player_name", None) or ""
        if state and _fold(state.get("name") or "") == _fold(stored):
            if scraped is not None and scraped > float(state.get("at") or 0):
                return True
        key = f"{NOT_LIVE_PREFIX}{pid}:{_fold(submitted_name)}"
        if conn.get(key):
            return False
    except Exception as e:
        # Without Redis there is no memory of a failed check, and asking WOM
        # on every submission is worse than a late rename.
        logger.debug("submitted_name_is_live failed closed: %s", e)
        return False
    try:
        live = bool(await request_update(submitted_name))
    except Exception as e:
        logger.debug("submitted_name_is_live: update request failed: %s", e)
        live = False
    if not live:
        try:
            conn.setex(key, _NOT_LIVE_TTL, "1")
        except Exception:
            pass
    return live


def wom_name_is_stale(player, wom_name, wom_updated_at=None, *, r=None) -> bool:
    """True when WOM's name for this row is one the account has already left.

    The roster sync asks this before it copies WOM's display name over ours.
    It holds only while all of these do:

    * the row's stored name is the one the plugin last confirmed;
    * WOM's name is one this account left through a plugin-proven rename;
    * WOM has not scraped the account since. ``updated_at`` only moves when
      the hiscores answer for the record's name, and they answer only for a
      name someone holds now, so a later scrape means the account really is
      back on that name.

    A name we have never seen for the account (it was renamed again without
    the plugin running) is not stale, and WOM wins as before.
    """
    try:
        if player is None or not wom_name:
            return False
        stored = getattr(player, "player_name", None) or ""
        if _fold(stored) == _fold(wom_name):
            return False
        account_hash = str(getattr(player, "account_hash", "") or "")
        if not account_hash or account_hash.startswith("wom_temp_"):
            return False
        state = _loads(_redis(r).hget(CONFIRMED_KEY, str(int(player.player_id))))
        if not state or _fold(state.get("name") or "") != _fold(stored):
            return False
        left = state.get("left") if isinstance(state.get("left"), dict) else {}
        left_at = left.get(_fold(wom_name))
        if left_at is None:
            return False
        seen = _epoch(wom_updated_at)
        return seen is None or seen <= float(left_at)
    except Exception as e:
        logger.debug("wom_name_is_stale failed open: %s", e)
        return False


def name_left_by(name, wom_updated_at=None, *, r=None) -> int | None:
    """The player_id that left ``name`` through a plugin-proven rename, when
    WOM's record under that name has not been scraped since. The roster sync
    uses it to avoid minting a second row for an account we already hold."""
    try:
        if not name:
            return None
        entry = _loads(_redis(r).hget(LEFT_KEY, _fold(name)))
        if not entry or entry.get("player_id") is None:
            return None
        seen = _epoch(wom_updated_at)
        if seen is not None and seen > float(entry.get("at") or 0):
            return None
        return int(entry["player_id"])
    except Exception as e:
        logger.debug("name_left_by failed open: %s", e)
        return None


# ── telling Wise Old Man ─────────────────────────────────────────────────────

def _pair_key(old_name, new_name) -> str:
    return f"{str(old_name).strip()}\x1f{str(new_name).strip()}"


def queue_for_wom(old_name, new_name, *, r=None, now=None) -> bool:
    """Queue one rename for ``POST /names``. A pair sent in the last week is
    not queued again."""
    try:
        conn = _redis(r)
        if conn.get(f"{WOM_SENT_PREFIX}{_fold(old_name)}>{_fold(new_name)}"):
            return False
        now = float(now if now is not None else time.time())
        return bool(conn.hsetnx(WOM_QUEUE_KEY, _pair_key(old_name, new_name),
                                json.dumps({"queued": now, "attempts": 0, "next": now})))
    except Exception as e:
        logger.debug("queue_for_wom failed: %s", e)
        return False


async def drain_wom_queue(submit, *, limit: int = 5, r=None, now=None) -> dict:
    """Send queued renames to WOM. ``submit(old, new)`` returns ``"ok"``,
    ``"rejected"`` (WOM answered and will not take it: already pending, old
    name not tracked) or ``"retry"`` (no answer worth trusting)."""
    stats = {"sent": 0, "rejected": 0, "retry": 0, "dropped": 0}
    try:
        conn = _redis(r)
        entries = conn.hgetall(WOM_QUEUE_KEY) or {}
    except Exception as e:
        logger.debug("drain_wom_queue: queue unreadable: %s", e)
        return stats
    now = float(now if now is not None else time.time())
    done = 0
    for raw_key, raw_value in entries.items():
        if done >= limit:
            break
        key = _text(raw_key)
        state = _loads(raw_value)
        if now - float(state.get("queued") or now) > _MAX_QUEUE_AGE:
            conn.hdel(WOM_QUEUE_KEY, raw_key)
            stats["dropped"] += 1
            continue
        if float(state.get("next") or 0) > now:
            continue
        old_name, _, new_name = key.partition("\x1f")
        if not old_name or not new_name:
            conn.hdel(WOM_QUEUE_KEY, raw_key)
            continue
        done += 1
        try:
            outcome = await submit(old_name, new_name)
        except Exception as e:
            logger.warning("WOM name change %r -> %r raised: %s", old_name, new_name, e)
            outcome = "retry"
        if outcome in ("ok", "rejected"):
            conn.hdel(WOM_QUEUE_KEY, raw_key)
            conn.setex(f"{WOM_SENT_PREFIX}{_fold(old_name)}>{_fold(new_name)}", _SENT_TTL, outcome)
            stats["sent" if outcome == "ok" else "rejected"] += 1
            continue
        attempts = int(state.get("attempts") or 0) + 1
        if attempts >= _MAX_ATTEMPTS:
            conn.hdel(WOM_QUEUE_KEY, raw_key)
            stats["dropped"] += 1
            continue
        state.update(attempts=attempts, next=now + _RETRY_SECONDS * attempts)
        conn.hset(WOM_QUEUE_KEY, raw_key, json.dumps(state))
        stats["retry"] += 1
    return stats


# ── reading the history ──────────────────────────────────────────────────────

def previous_names(rows, current_name) -> list[dict]:
    """Names an account used to have, newest first, from its
    ``player_name_changes`` rows (``(old_name, new_name, created_at)``).

    One entry per name: when it was first seen and when the account last left
    it. Rows written while two sources disagreed repeat the same pair many
    times, which is why this folds by name instead of listing rows.
    """
    current = _fold(current_name or "")
    seen: dict[str, dict] = {}
    for old_name, new_name, created_at in rows:
        key = _fold(old_name or "")
        if not key:
            continue
        entry = seen.get(key)
        if entry is None:
            seen[key] = {"name": str(old_name), "first_changed_at": created_at,
                         "last_changed_at": created_at}
        else:
            if created_at < entry["first_changed_at"]:
                entry["first_changed_at"] = created_at
            if created_at > entry["last_changed_at"]:
                entry["last_changed_at"] = created_at
                entry["name"] = str(old_name)
    seen.pop(current, None)
    return sorted(seen.values(), key=lambda e: e["last_changed_at"], reverse=True)


def flap_repairs(rows) -> tuple[list, dict]:
    """What to change so one account's history reads as it happened.

    ``rows`` are ``(id, old_name, new_name)`` oldest first. Before the roster
    sync stopped copying WOM's stale name back, each real rename A -> B was
    followed by B -> A (the sync) and A -> B again (the next submission), over
    and over. A rename costs the player a 28-day wait, so a row that undoes
    the one before it is that artefact and not a second rename.

    The name an undo returns to is the one WOM still holds, which stays put
    while the account moves on (ikbro -> nice bruv -> Iameye, with WOM on
    ikbro throughout).

    Returns ``(ids_to_delete, {id: corrected_old_name})``. A pair "undo, redo"
    is deleted. An undo followed by a move to a third name is deleted and the
    move is re-pointed to start from the name the account really had. An undo
    with nothing after it is left alone: the row is sitting on the old name
    right now, and the next submission writes the real change again.
    """
    delete: list = []
    rewrite: dict = {}
    anchor = None        # the name WOM still holds (folded): what an undo returns to
    true = None          # (folded, as written) the name the account really has
    pending = None       # id of an undo waiting to see what follows it
    for row_id, old_name, new_name in rows:
        old, new = _fold(old_name or ""), _fold(new_name or "")
        if pending is not None:
            undo, pending = pending, None
            if old == anchor and new == true[0]:
                delete.extend([undo, row_id])          # undo + redo
                continue
            if old == anchor:
                delete.append(undo)                    # undo, then a third name
                rewrite[row_id] = true[1]
                true = (new, new_name)
                continue
            # Not the pattern: the undo was a real change after all.
            anchor, true = true[0], (anchor, old_name)
        if true is not None and old == true[0] and new == anchor:
            pending = row_id
            continue
        anchor, true = old, (new, new_name)
    return delete, rewrite
