"""Is the core Discord bot online, for how much of the last 30 days, and in how
many servers: the figures behind the homepage's bot card.

The core bot records one bit per UTC minute while its gateway connection is up
(``beat``, every 15s); the web API reads them back (``snapshot``). A minute
counts as up when the bot was connected at any point in it, so a restart that
is back within the minute costs nothing and anything longer shows.

Redis being down must never break the bot or the page: every function here is
fail-open, and an unknown figure is None, never a guess.

Redis is the live copy; ``bot_uptime_days`` in the database is the lasting one
(and is in the nightly backup). ``sync`` merges them both ways every five
minutes, so a flushed Redis gets its history back and loses at most the last
few minutes.

Keyspace:
  status:bot:core:up:{yyyymmdd}  bitmap, bit = minute of that UTC day; TTL 32d
  status:bot:core:since          unix ts recording began. History shorter than
                                 30 days is reported as the shorter window.
  status:bot:core:beat           unix ts of the last beat
  status:bot:core:guilds         server count from the last complete listing
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

PREFIX = "status:bot:core"
SINCE_KEY = f"{PREFIX}:since"
BEAT_KEY = f"{PREFIX}:beat"
GUILDS_KEY = f"{PREFIX}:guilds"

WINDOW_MINUTES = 30 * 1440
DAY_TTL = 32 * 86400
# Six missed beats: longer than a routine restart (~15s), so the dot does not
# flicker on a deploy.
ONLINE_SECONDS = 90
# Below this a percentage says more about when recording began than about the bot.
MIN_WINDOW_MINUTES = 60
DAY_BYTES = 180
EPOCH = date(1970, 1, 1)


def _conn(r=None):
    if r is not None:
        return r
    try:
        from utils.redis import redis_client

        return getattr(redis_client, "client", None)
    except Exception:
        return None


def _day(minute: int) -> date:
    return EPOCH + timedelta(days=minute // 1440)


def day_key(minute: int) -> str:
    """Bitmap key holding this epoch minute."""
    return f"{PREFIX}:up:{_day(minute):%Y%m%d}"


def beat(*, r=None, now: Optional[float] = None) -> None:
    """Mark the bot connected right now. Call only while the gateway is ready."""
    conn = _conn(r)
    if conn is None:
        return
    try:
        ts = int(now if now is not None else time.time())
        minute = ts // 60
        key = day_key(minute)
        pipe = conn.pipeline(transaction=False)
        pipe.setnx(SINCE_KEY, ts)
        pipe.setbit(key, minute % 1440, 1)
        pipe.expire(key, DAY_TTL)
        pipe.set(BEAT_KEY, ts)
        pipe.execute()
    except Exception:
        pass


def record_guild_count(count: int, *, r=None) -> None:
    """Remember how many servers a complete listing returned."""
    conn = _conn(r)
    if conn is None:
        return
    try:
        conn.set(GUILDS_KEY, int(count))
    except Exception:
        pass


def _union(a: Optional[bytes], b: Optional[bytes]) -> bytes:
    """Minutes up in either copy, padded to a whole day."""
    a, b = (bytes(x or b"")[:DAY_BYTES].ljust(DAY_BYTES, b"\0") for x in (a, b))
    return bytes(x | y for x, y in zip(a, b))


def sync(session_factory=None, *, r=None, now: Optional[float] = None) -> int:
    """Merge the Redis and database copies of the last 30 days, both ways.

    Only ever adds minutes, and only moves the start of recording earlier, so
    neither copy can damage the other. Returns the days changed. Raises on a
    database or Redis fault: the caller logs it and the next run catches up.
    """
    from db.models import BotUptimeDay

    if session_factory is None:
        from db.models import Session as session_factory
    conn = _conn(r)
    if conn is None:
        return 0
    today = int(now if now is not None else time.time()) // 86400
    oldest = today - WINDOW_MINUTES // 1440
    s = session_factory()
    try:
        rows = {(row.day - EPOCH).days: row for row in s.query(BotUptimeDay).filter(
            BotUptimeDay.day >= EPOCH + timedelta(days=oldest))}
        starts = [d * 1440 + row.first_minute for d, row in rows.items()]
        since = conn.get(SINCE_KEY)
        if since is not None:
            starts.append(int(since) // 60)
        if not starts:
            return 0
        start = min(starts)
        changed = 0
        for d in range(max(oldest, start // 1440), today + 1):
            key, row = day_key(d * 1440), rows.get(d)
            live = conn.get(key)
            up = _union(live, row.up if row else None)
            first = max(0, start - d * 1440)
            touched = False
            if row is None:
                s.add(BotUptimeDay(day=EPOCH + timedelta(days=d), first_minute=first, up=up))
                touched = True
            elif bytes(row.up) != up or row.first_minute != first:
                row.up, row.first_minute = up, first
                touched = True
            if _union(live, None) != up:
                # OR on the server: a beat landing meanwhile is not lost.
                conn.set(f"{key}:merge", up)
                conn.bitop("OR", key, key, f"{key}:merge")
                conn.delete(f"{key}:merge")
                conn.expire(key, DAY_TTL)
                touched = True
            changed += touched
        s.commit()
        if since is None or start < int(since) // 60:
            conn.set(SINCE_KEY, start * 60)
        return changed
    finally:
        s.close()


def _bit(bitmap: Optional[bytes], offset: int) -> int:
    """SETBIT order: bit 0 is the most significant bit of byte 0."""
    byte = offset >> 3
    if not bitmap or byte >= len(bitmap):
        return 0
    return (bitmap[byte] >> (7 - (offset & 7))) & 1


def uptime(*, r=None, now: Optional[float] = None) -> tuple[Optional[float], int]:
    """(percent, minutes it covers). Percent is None until an hour is recorded.

    Covers complete minutes only: the one in progress may not have been marked
    yet. Rounded down, so only a spotless window ever reads 100.
    """
    conn = _conn(r)
    if conn is None:
        return None, 0
    try:
        since = conn.get(SINCE_KEY)
        if since is None:
            return None, 0
        end = int(now if now is not None else time.time()) // 60
        start = max(int(since) // 60, end - WINDOW_MINUTES)
        window = end - start
        if window < MIN_WINDOW_MINUTES:
            return None, max(0, window)
        days = list(range(start // 1440, (end - 1) // 1440 + 1))
        bitmaps = dict(zip(days, conn.mget([day_key(d * 1440) for d in days])))
        up = sum(_bit(bitmaps[m // 1440], m % 1440) for m in range(start, end))
        return (up * 10000 // window) / 100, window
    except Exception:
        return None, 0


def snapshot(*, r=None, now: Optional[float] = None) -> Optional[dict]:
    """The card's payload, or None when the bot has never reported (or Redis is
    unreachable), in which case there is nothing true to show."""
    conn = _conn(r)
    if conn is None:
        return None
    try:
        ts = int(now if now is not None else time.time())
        last, guilds = conn.mget([BEAT_KEY, GUILDS_KEY])
        if last is None:
            return None
        pct, window = uptime(r=conn, now=ts)
        return {
            "online": ts - int(last) <= ONLINE_SECONDS,
            "guilds": int(guilds) if guilds is not None else None,
            "uptime_pct": pct,
            "uptime_window_minutes": window,
        }
    except Exception:
        return None
