"""The narrow fallback to Wise Old Man for the WOM-shaped API.

Owner's rule (2026-12-05): only for players we already track, only where our
own store has nothing to say, cached, under a daily budget, and labelled in
the response (``X-Data-Source: wiseoldman``). A player we do not track is
never looked up for a third party: WOM's developer asked us to cut our call
volume (2026-11-07), and relaying other people's traffic would be the
opposite.

Two things come from here: a tracked player's details when we have never
managed a reading of them, and a player's name history, which WOM has kept
for years and we only started recording on 2026-12-05.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

DAILY_BUDGET = 500
CACHE_SECONDS = 6 * 3600
_KINDS = {"details": ("/players/{}", dict), "names": ("/players/{}/names", list)}


def _redis():
    from utils.redis import RedisClient

    return RedisClient().client


def budget_left(conn=None, now: Optional[datetime] = None) -> int:
    try:
        conn = conn or _redis()
        used = int(conn.get(f"wom:fallback:count:{(now or datetime.utcnow()):%Y%m%d}") or 0)
        return max(0, DAILY_BUDGET - used)
    except Exception:
        return 0


async def player(kind: str, username: str) -> Optional[Any]:
    """WOM's own answer for a tracked player (``kind``: ``details`` or
    ``names``), or None: unknown to WOM, out of budget, or WOM unreachable.
    Never raises."""
    path, expect = _KINDS[kind]
    name = (username or "").strip().lower()
    if not name:
        return None
    try:
        conn = _redis()
        cache_key = f"wom:fallback:{kind}:{name}"
        cached = conn.get(cache_key)
        if cached is not None:
            return json.loads(cached)
        if budget_left(conn) <= 0:
            return None
        day_key = f"wom:fallback:count:{datetime.utcnow():%Y%m%d}"
        conn.incr(day_key)
        conn.expire(day_key, 3 * 86400)

        from wom import routes

        from utils import wiseoldman

        route = routes.Route("GET", path).compile(name)
        data = await wiseoldman._fetch_bulk_route(route, f"wom:fallback:raw:{kind}:{name}", expect=expect)
        if data is None:
            # Remember the miss for a while so one unknown name is one call.
            conn.setex(cache_key, 3600, json.dumps(None))
            return None
        conn.setex(cache_key, CACHE_SECONDS, json.dumps(data))
        return data
    except Exception:
        return None
