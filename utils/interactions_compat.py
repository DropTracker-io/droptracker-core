"""Two fixes to interactions.py 5.16, applied before a bot connects.

**Unknown enum values.** Discord adds values to its enums before the library does. interactions.py
converts them with a plain ``Enum(value)``, which raises, and the raise happens
inside its gateway event processors: the whole event is dropped. Since
2026-10-25 Discord sends embeds of type ``"components"``, so a reaction or an
edit on such a message crashed ``_on_raw_message_reaction_add`` /
``_on_raw_message_update`` with ``'components' is not a valid EmbedType``
(Sentry).

``install()`` gives the affected enums a ``_missing_`` that returns a
stand-in member carrying the raw value (named ``UNKNOWN_<VALUE>``), so the
event parses and nothing that reads ``embed.type`` breaks.

**Timer leak.** Between runs ``Task._task_loop`` waits on
``create_task(self._stop.wait())`` with a timeout and never cancels that waiter
when the timeout wins, which is every normal tick. Each tick of each
``@Task.create`` timer therefore left one pending asyncio task behind for good:
about 65 a minute on the core bot, 43,758 after half a day. ``_task_loop`` below
is the library's loop with the waiter always cleaned up.

Idempotent; every bot entry point calls ``install()`` before connecting.
"""
from __future__ import annotations

import asyncio
from datetime import datetime

_PATCHED = False


def _tolerant_missing(cls, value):
    if not isinstance(value, str):
        return None
    member = object.__new__(cls)
    member._name_ = f"UNKNOWN_{value.upper()}"
    member._value_ = value
    return member


async def _task_loop(self, *args, **kwargs) -> None:
    running = set()
    while not self._stop.is_set():
        fire_time = self.trigger.next_fire()
        if fire_time is None:
            return self.stop()

        waiter = asyncio.create_task(self._stop.wait())
        try:
            timeout = (fire_time - datetime.now(tz=fire_time.tzinfo)).total_seconds()
            done, _ = await asyncio.wait([waiter], timeout=timeout)
        finally:
            waiter.cancel()  # no-op once finished; the library leaves it pending
        if waiter in done:
            return None

        task = self._fire(fire_time, *args, **kwargs)
        running.add(task)
        task.add_done_callback(running.discard)


def install() -> None:
    global _PATCHED
    if _PATCHED:
        return
    from interactions.models.discord.enums import EmbedType
    from interactions.models.internal.tasks.task import Task

    EmbedType._missing_ = classmethod(_tolerant_missing)
    Task._task_loop = _task_loop
    _PATCHED = True
