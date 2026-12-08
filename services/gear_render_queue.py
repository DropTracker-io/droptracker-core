"""Deferred gear renders: a Redis queue drained by the intake API's workers.

A gear render is background work (the picture decorates later notifications)
and arrives in bursts: on 2026-10-20 a game-update login wave asked for far
more renders per minute than the box can draw. Rendering each one inline from
its upload meant a burst either spawned browsers without bound (the API ran out
of threads) or, once capacity was capped, dropped renders. A dropped render
costs the outfit its picture until the player changes gear and comes back.

So uploads only enqueue, and a few drainers per worker render at whatever rate
:mod:`services.page_screenshot`'s caps allow:

* ``gear:render:queue`` is a sorted set of ``"{player_id}:{fingerprint}"``
  scored by the time the render becomes *due*, so a repeat upload of the same
  outfit is one entry.
* Renders are deferred by ``RENDER_DELAY_SECONDS`` and dropped when, by then,
  nothing shows that outfit (:func:`_still_wanted`: not the current outfit, not
  the pinned one, no personal best set in it). Players change outfits far more
  often than any picture is looked at: 36k renders a day for ~9k players, each
  a software-WebGL chromium screenshot, was the box's largest CPU cost
  (2026-12-08). An outfit dropped here is rendered when it is worn again.
* Members of clans whose notification layouts show the picture
  (``{gear_image_url}``) are not deferred: their next personal best may arrive
  within the delay, and it should carry the picture as it always did.
* Newest due first: under a backlog the outfit a player is wearing *now* is the
  one their next personal best will show.
* Entries older than ``MAX_AGE_SECONDS`` are dropped unrendered, and the set is
  trimmed to ``MAX_LEN`` oldest-first, so a backlog that cannot drain stays
  bounded. An outfit dropped here is re-rendered when it is worn again.
* A render that cannot get capacity goes back with its original score.
* No Redis: :func:`enqueue` renders inline instead (the old behaviour).
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Optional

QUEUE_KEY = "gear:render:queue"
MAX_AGE_SECONDS = 24 * 3600
MAX_LEN = 50_000
#: Drainers per process. page_screenshot's per-process cap is the real limit;
#: matching it keeps every slot busy without piling up waiters.
DRAINERS = 2
#: How long one drainer waits for capacity before putting the job back.
_SLOT_WAIT_SECONDS = 20.0
_IDLE_POLL_SECONDS = 1.0
_BUSY_BACKOFF_SECONDS = 2.0


def _env_seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, default)))
    except (TypeError, ValueError):
        return default


#: How long an uploaded outfit waits before it is drawn; 0 restores the old
#: render-everything behaviour.
RENDER_DELAY_SECONDS = _env_seconds("GEAR_RENDER_DELAY_SECONDS", 120)
#: How long the set of players who are never deferred is reused.
_IMMEDIATE_TTL_SECONDS = 300.0
_immediate_cache: dict = {"at": 0.0, "ids": None}
#: Drop/render counters, logged per process so the effect is measurable.
_STATS_INTERVAL_SECONDS = 600.0
_stats: dict = {"since": time.monotonic(), "rendered": 0, "superseded": 0}


def _redis():
    try:
        from utils.redis import RedisClient

        return RedisClient().client
    except Exception:
        return None


def _member(player_id: int, fingerprint: str) -> str:
    return f"{int(player_id)}:{fingerprint}"


def _parse(member) -> Optional[tuple[int, str]]:
    if isinstance(member, bytes):
        member = member.decode("utf-8", "replace")
    pid, sep, fp = str(member).partition(":")
    if not sep or not fp:
        return None
    try:
        return int(pid), fp
    except ValueError:
        return None


def _immediate_player_ids() -> Optional[frozenset]:
    """Players in a clan whose active notification layout shows the picture.

    None when it cannot be worked out; the caller then renders immediately,
    which is the old behaviour. Blocking; call off-loop.
    """
    now = time.monotonic()
    ids = _immediate_cache["ids"]
    if ids is not None and now - _immediate_cache["at"] < _IMMEDIATE_TTL_SECONDS:
        return ids
    try:
        from sqlalchemy import text

        from db.models import Session

        session = Session()
        try:
            rows = session.execute(text(
                "SELECT DISTINCT uga.player_id FROM user_group_association uga "
                "JOIN group_component_layouts l ON l.group_id = uga.group_id "
                "WHERE l.active = 1 AND l.layout LIKE '%gear_image_url%' "
                "AND uga.player_id IS NOT NULL"
            )).fetchall()
        finally:
            session.close()
        ids = frozenset(int(r[0]) for r in rows)
    except Exception as exc:
        print(f"Gear render queue: could not load immediate-render players ({exc})")
        return None
    _immediate_cache.update(at=now, ids=ids)
    return ids


def _render_delay(player_id: int) -> float:
    """Seconds to defer this player's render. Blocking; call off-loop."""
    if RENDER_DELAY_SECONDS <= 0:
        return 0.0
    ids = _immediate_player_ids()
    if ids is None or int(player_id) in ids:
        return 0.0
    return RENDER_DELAY_SECONDS


def _still_wanted(player_id: int, fingerprint: str) -> bool:
    """Whether anything shows this outfit: current, pinned, or a personal best.

    Fails open (True): an unneeded render costs CPU, a skipped needed one
    costs a picture. Blocking; call off-loop.
    """
    try:
        from db.models import PersonalBestEntry, PersonalBestLoadout, PlayerState, Session

        session = Session()
        try:
            state = (
                session.query(PlayerState.model_fingerprint,
                              PlayerState.pinned_model_fingerprint)
                .filter(PlayerState.player_id == int(player_id))
                .first()
            )
            if state is not None and fingerprint in (state[0], state[1]):
                return True
            pb = (
                session.query(PersonalBestLoadout.pb_id)
                .join(PersonalBestEntry, PersonalBestEntry.id == PersonalBestLoadout.pb_id)
                .filter(
                    PersonalBestEntry.player_id == int(player_id),
                    PersonalBestLoadout.model_fingerprint == fingerprint,
                )
                .first()
            )
            return pb is not None
        finally:
            session.close()
    except Exception as exc:
        print(f"Gear render queue: could not check outfit for player {player_id} ({exc})")
        return True


def _forget_rerender_lock(r, player_id: int, fingerprint: str) -> None:
    """A skipped outfit must be renderable the next time it is worn.

    ``api/routes/player_model._render_if_missing`` holds an hourly lock per
    outfit; left in place it would keep a re-worn outfit pictureless for up
    to an hour after a skip.
    """
    try:
        r.delete(f"gear:rerender:{int(player_id)}:{fingerprint}")
    except Exception:
        pass


def _count(outcome: str) -> None:
    _stats[outcome] = _stats.get(outcome, 0) + 1
    now = time.monotonic()
    if now - _stats["since"] >= _STATS_INTERVAL_SECONDS:
        print(f"[gear-render] pid={os.getpid()} {now - _stats['since']:.0f}s: "
              f"rendered={_stats['rendered']} superseded={_stats['superseded']}",
              flush=True)
        _stats.update(since=now, rendered=0, superseded=0)


async def enqueue(player_id: int, fingerprint: str) -> None:
    """Queue a render, or render inline when the queue is unreachable."""
    r = _redis()
    if r is not None:
        try:
            def push():
                due = time.time() + _render_delay(player_id)
                pipe = r.pipeline()
                pipe.zadd(QUEUE_KEY, {_member(player_id, fingerprint): due}, nx=True)
                pipe.zremrangebyrank(QUEUE_KEY, 0, -(MAX_LEN + 1))
                pipe.execute()

            await asyncio.to_thread(push)
            return
        except Exception as exc:
            print(f"Gear render queue unavailable ({exc}); rendering inline")
    from services.gear_image import render_gear_image

    await render_gear_image(player_id, fingerprint)


def _pop_due(r):
    """Claim the newest entry that is due: ``(member, score)`` or None.

    The ZREM is the claim — another drainer (in this or another worker) that
    read the same entry gets 0 back and moves on.
    """
    found = r.zrevrangebyscore(QUEUE_KEY, time.time(), "-inf",
                               start=0, num=1, withscores=True)
    if not found:
        return None
    member, score = found[0]
    if not r.zrem(QUEUE_KEY, member):
        return False
    return member, score


async def _drain_once(r) -> bool:
    """Render the newest due outfit. False when there was nothing to do."""
    popped = await asyncio.to_thread(_pop_due, r)
    if popped is None:
        return False
    if popped is False:
        return True  # lost the claim to another drainer
    member, score = popped
    if time.time() - float(score) > MAX_AGE_SECONDS:
        return True
    job = _parse(member)
    if job is None:
        return True
    if not await asyncio.to_thread(_still_wanted, *job):
        await asyncio.to_thread(_forget_rerender_lock, r, *job)
        _count("superseded")
        return True

    from services.gear_image import render_gear_image
    from services.page_screenshot import ScreenshotBusy

    try:
        await render_gear_image(*job, raise_busy=True,
                                queue_timeout=_SLOT_WAIT_SECONDS)
        _count("rendered")
    except ScreenshotBusy:
        # Back in line where it was; someone else's slot frees up soon.
        await asyncio.to_thread(r.zadd, QUEUE_KEY, {member: float(score)}, nx=True)
        await asyncio.sleep(_BUSY_BACKOFF_SECONDS)
    except Exception as exc:
        print(f"Queued gear render failed for player {job[0]}: {exc}")
    return True


async def _drainer() -> None:
    while True:
        r = _redis()
        try:
            if r is None or not await _drain_once(r):
                await asyncio.sleep(_IDLE_POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Gear render drainer error: {exc}")
            await asyncio.sleep(_IDLE_POLL_SECONDS * 5)


def start(n: int = DRAINERS) -> list[asyncio.Task]:
    """Start the drainers on the running loop; cancel the tasks to stop."""
    return [asyncio.create_task(_drainer(), name=f"gear-render-drainer-{i}")
            for i in range(n)]
