"""How many collection log slots a player has after a new unlock (bug #264).

The plugin reads the game's COLLECTION_COUNT varp when the unlock message
arrives. Usually the game has not counted the new slot yet, so the server
added one. But the varp is not reliably behind by exactly one: some reads
already include the slot (Diva: the game said 1174/1738, we posted 1175),
and some are stale by more than one (three unlocks in 16 seconds all read the
same value). Over a week, same-player unlocks less than an hour apart stepped
+1 3,399 times, 0 1,223 times and +2 442 times.

Two facts make a better estimate:

* The varp never runs AHEAD of the real count, so ``raw`` is a lower bound.
* Every new unlock adds exactly one slot, so the last count we posted plus
  one is the next count, as long as we saw every unlock in between.

So the estimate is ``max(raw, last + 1)``, and ``raw + 1`` (the old guess)
only when there is no earlier count to chain from. The game's own figure,
from the clan broadcast "... (1174/1738)", is the truth: it re-anchors the
chain, and when it arrives before the plugin's copy of the same unlock it is
used as is.

State lives in Redis (``clog:slots:{world}:{player_id}``), one small JSON
object per player. Every helper here fails open to the old behaviour.
"""
from __future__ import annotations

import json
import time
from typing import Optional

KEY_TEMPLATE = "clog:slots:{world}:{player_id}"
#: A chain is only as good as the unlocks we saw; a month of silence is
#: long enough that the plugin was surely off for some of them.
TTL_SECONDS = 30 * 24 * 3600
#: How fresh the clan broadcast's figure must be to stand in for the plugin's
#: reading of the SAME unlock (the two copies arrive seconds apart).
TRUTH_FRESH_SECONDS = 600


def plugin_reading(clog_data) -> Optional[tuple]:
    """``(raw_done, total)`` from the plugin's ``slots`` field ("813/1612"),
    or None when it is missing or unreadable."""
    raw = (clog_data or {}).get("slots")
    if not isinstance(raw, str) or "/" not in raw:
        return None
    done, _, total = raw.partition("/")
    try:
        done, total = int(done.strip()), int(total.strip())
    except ValueError:
        return None
    if total <= 0 or done <= 0:
        return None
    return done, total


def _same_item(a, b) -> bool:
    return bool(a) and bool(b) and str(a).strip().lower() == str(b).strip().lower()


def estimate(raw_done: int, total: int, anchor: Optional[dict], item_name,
             now: Optional[float] = None) -> int:
    """Slots unlocked after this unlock. ``anchor`` is the stored state
    (``{"n", "item", "ts", "truth"}``) or None. Pure."""
    now = time.time() if now is None else now
    best = raw_done + 1
    if anchor:
        try:
            n = int(anchor.get("n") or 0)
            ts = float(anchor.get("ts") or 0)
        except (TypeError, ValueError):
            n, ts = 0, 0.0
        if n > 0:
            if (anchor.get("truth") and _same_item(anchor.get("item"), item_name)
                    and now - ts <= TRUTH_FRESH_SECONDS):
                # The clan broadcast of this very unlock got here first.
                best = n
            else:
                best = max(raw_done, n + 1)
    return max(1, min(best, total)) if total > 0 else max(1, best)


def _redis():
    from utils.redis import redis_client

    return redis_client.client


def _key(world_type, player_id) -> str:
    return KEY_TEMPLATE.format(world=world_type or "main", player_id=int(player_id))


def load_anchor(world_type, player_id) -> Optional[dict]:
    try:
        raw = _redis().get(_key(world_type, player_id))
        if not raw:
            return None
        data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_anchor(world_type, player_id, n: int, item_name, truth: bool = False,
                now: Optional[float] = None) -> None:
    try:
        payload = {
            "n": int(n),
            "item": str(item_name or "")[:80],
            "ts": time.time() if now is None else now,
            "truth": bool(truth),
        }
        _redis().set(_key(world_type, player_id), json.dumps(payload), ex=TTL_SECONDS)
    except Exception:
        pass


def should_take_truth(anchor: Optional[dict], item_name, stamp: float) -> bool:
    """Whether the clan broadcast's figure may replace the stored anchor.

    Always, unless the anchor already records a LATER, different unlock (a
    broadcast that arrived after the plugin's copy of the next unlock would
    otherwise drag the chain back one). Pure."""
    if not anchor:
        return True
    try:
        ts = float(anchor.get("ts") or 0)
    except (TypeError, ValueError):
        return True
    return not (ts > stamp and not _same_item(anchor.get("item"), item_name))


def record_truth(world_type, player_id, slots, item_name, stamp: Optional[float] = None) -> None:
    """The clan broadcast's exact count for one unlock. Best-effort."""
    try:
        slots = int(slots)
    except (TypeError, ValueError):
        return
    if slots <= 0:
        return
    stamp = time.time() if stamp is None else float(stamp)
    if should_take_truth(load_anchor(world_type, player_id), item_name, stamp):
        save_anchor(world_type, player_id, slots, item_name, truth=True, now=stamp)
