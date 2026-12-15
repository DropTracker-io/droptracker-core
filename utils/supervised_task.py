"""Keep a long-running background loop alive.

``asyncio.create_task(loop())`` on its own is fire-and-forget: if the loop
raises, the task ends, the exception sits unretrieved, and nothing says so.
That is how the GitHub Pages publisher died at boot on 2026-12-12 (Redis was
still loading its dataset) and stayed dead for three days, which cut every
webhook-mode plugin off from its endpoint list.

``supervise`` wraps the loop: an exception is logged, reported through
``on_crash``, and the loop is started again after a backoff. A loop that
*returns* normally is left alone (some loops exit on purpose, e.g. on dev),
and cancellation always propagates so shutdown still works.
"""
from __future__ import annotations

import asyncio
import traceback
from typing import Awaitable, Callable, Optional

#: Backoff between restarts: 30s, 60s, 120s ... capped at 10 minutes.
BASE_BACKOFF_SECONDS = 30
MAX_BACKOFF_SECONDS = 600


def backoff_seconds(crashes: int) -> int:
    """Delay before restart number ``crashes`` (1-based)."""
    n = max(1, crashes)
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** (n - 1)))


async def supervise(
    name: str,
    loop_factory: Callable[[], Awaitable[None]],
    *,
    is_shutting_down: Callable[[], bool] = lambda: False,
    on_crash: Optional[Callable[[str, BaseException, int], Awaitable[None]]] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Run ``loop_factory()`` and restart it whenever it raises."""
    crashes = 0
    while not is_shutting_down():
        try:
            await loop_factory()
            return  # a clean return is deliberate; do not restart
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - this is the point
            crashes += 1
            delay = backoff_seconds(crashes)
            print(f"[supervise] {name} crashed (#{crashes}), restarting in {delay}s: {exc!r}")
            traceback.print_exc()
            if on_crash is not None:
                try:
                    await on_crash(name, exc, crashes)
                except Exception as report_exc:  # noqa: BLE001
                    print(f"[supervise] crash report for {name} failed: {report_exc!r}")
            await sleep(delay)
