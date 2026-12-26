"""Keep a player's stored collection log current between reads of the log.

``player_clog_items`` used to have one writer, the plugin's state sync, and
the game only sends the log's contents while the log is open. So a player who
synced with two abyssal whips and then got a third still read as two until
they opened the log again, and a new slot stayed empty for anyone whose client
does not sync.

Two more writers, both from what the plugin already submits:

* :func:`record_unlock`: the game said "New item added to your collection
  log". The slot is filled (quantity at least 1).
* :func:`record_drop`: the player received an item that has a slot. Its count
  goes up by the amount received.

One new item usually arrives as both, in either order, and must count once.
A short-lived Redis note per (player, slot) says which of the two got there
first, so the second one settles the count instead of adding to it. Without
Redis a drop simply adds, which can leave a brand new slot one too high until
the next read of the log.

A complete read of the log stays the authority: it writes the game's own
numbers over ours (``api/routes/state_sync.py``), so anything miscounted here
is put right the next time the player opens their log. The plugin keeps
resending the last read for the rest of the session, though, and those copies
must not undo a count raised here; see :func:`fresh_read`.

Main worlds only, and never a manual submission.
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import text

#: Which of the two submissions for a new item was seen first.
PAIR_KEY_TEMPLATE = "clog:pair:{player_id}:{slot_id}"
#: The two arrive within seconds; this also covers a queue backlog.
PAIR_TTL_SECONDS = 300
_UNLOCK, _DROP = "unlock", "drop"

_INSERT = (
    "INSERT INTO player_clog_items (player_id, item_id, quantity, first_seen_at, updated_at) "
    "VALUES (:pid, :slot, :qty, NOW(), NOW()) ON DUPLICATE KEY UPDATE "
)
_ADD = text(_INSERT + "quantity = quantity + VALUES(quantity), updated_at = NOW()")
_AT_LEAST = text(
    _INSERT + "updated_at = IF(quantity < VALUES(quantity), NOW(), updated_at), "
    "quantity = GREATEST(quantity, VALUES(quantity))"
)


def slot_for(item_id=None, item_name=None) -> Optional[int]:
    """The collection log slot an item fills, as the id the log itself uses,
    or ``None`` when it is not a slot.

    An id wins. The name stands in only when exactly one slot has it: an
    unlock's id is resolved from the item's name by the client and can be a
    different item of the same name (Coal bag 764 against the log's 25627),
    while 26 slots are all called "Ancient page".
    """
    from utils.clog_collections import _layout

    pages, other = _layout()
    if not pages:
        return None
    slots, by_name = _slots(id(pages))
    try:
        wanted = int(item_id) if item_id not in (None, "") else None
    except (TypeError, ValueError):
        wanted = None
    if wanted is not None:
        if wanted in slots:
            return wanted
        if other.get(wanted) in slots:
            return other[wanted]
    name = str(item_name or "").strip().lower()
    return by_name.get(name) if name else None


_SLOTS_CACHE: tuple = (None, frozenset(), {})


def _slots(layout_key):
    """``(slot ids, {name: slot id} for names only one slot has)``."""
    global _SLOTS_CACHE
    if _SLOTS_CACHE[0] != layout_key:
        from utils.clog_collections import _layout

        ids, names = set(), {}
        for _title, items, item_names in _layout()[0]:
            for index, slot in enumerate(items):
                ids.add(slot)
                if index < len(item_names) and item_names[index]:
                    names.setdefault(item_names[index], set()).add(slot)
        unique = {name: next(iter(found)) for name, found in names.items() if len(found) == 1}
        _SLOTS_CACHE = (layout_key, frozenset(ids), unique)
    return _SLOTS_CACHE[1], _SLOTS_CACHE[2]


def _redis():
    from utils.redis import redis_client

    return redis_client.client


def _pair_key(player_id, slot_id) -> str:
    return PAIR_KEY_TEMPLATE.format(player_id=int(player_id), slot_id=int(slot_id))


def _take_note(player_id, slot_id) -> Optional[str]:
    """Read and clear the note for this slot. ``None`` without Redis."""
    try:
        client = _redis()
        key = _pair_key(player_id, slot_id)
        value = client.get(key)
        if value is None:
            return None
        client.delete(key)
        return value.decode() if isinstance(value, bytes) else str(value)
    except Exception:
        return None


def _leave_note(player_id, slot_id, value) -> None:
    try:
        _redis().setex(_pair_key(player_id, slot_id), PAIR_TTL_SECONDS, value)
    except Exception:
        pass


def _write(session, statement, player_id, slot_id, quantity) -> bool:
    """Run one upsert in a savepoint. True when it created the row."""
    with session.begin_nested():
        result = session.execute(
            statement, {"pid": int(player_id), "slot": int(slot_id), "qty": int(quantity)}
        )
    # MySQL: 1 = inserted, 2 = updated, 0 = already that value.
    return getattr(result, "rowcount", 0) == 1


def record_unlock(session, player_id, item_id=None, item_name=None) -> Optional[int]:
    """Fill the slot a "new collection log item" message names.

    Returns the slot id, or ``None`` when the item cannot be placed on one
    slot. Never raises; the caller commits.
    """
    try:
        slot_id = slot_for(item_id, item_name)
        if slot_id is None or player_id is None:
            return None
        _write(session, _AT_LEAST, player_id, slot_id, 1)
        note_unlock(player_id, slot_id)
        return slot_id
    except Exception as e:
        print(f"[ClogLive] unlock not recorded for player {player_id} item {item_id}: {e}")
        return None


def note_unlock(player_id, slot_id) -> None:
    """A new slot was just reported filled, by the unlock message or by the
    sync the plugin sends alongside it. If its drop already counted, the pair
    is complete; otherwise the drop that follows must not add to it."""
    if _take_note(player_id, slot_id) != _DROP:
        _leave_note(player_id, slot_id, _UNLOCK)


def record_drop(session, player_id, item_id, quantity) -> Optional[int]:
    """Count a received item against its slot.

    Returns the slot id, or ``None`` when the item has no slot. Never raises;
    the caller commits.
    """
    try:
        slot_id = slot_for(item_id)
        quantity = int(quantity or 0)
        if slot_id is None or player_id is None or quantity <= 0:
            return None
        if _take_note(player_id, slot_id) == _UNLOCK:
            # The unlock for this very item got here first and filled the
            # slot with 1; this drop is that item, not another one.
            _write(session, _AT_LEAST, player_id, slot_id, quantity)
        elif _write(session, _ADD, player_id, slot_id, quantity):
            _leave_note(player_id, slot_id, _DROP)
        return slot_id
    except Exception as e:
        print(f"[ClogLive] drop not counted for player {player_id} item {item_id}: {e}")
        return None


def fresh_read(snapshot) -> bool:
    """Whether a sync's items were just read from the open collection log.

    The plugin keeps the last read in memory and sends it again with every
    later sync of the session (login, interval, a new slot), by which time its
    counts can be behind ours. Only the sync a completed read triggers carries
    the game's numbers as they are now, and only that one may lower a count.
    """
    return (
        isinstance(snapshot, dict)
        and snapshot.get("source") == "clog"
        and snapshot.get("clog_complete") is True
    )
