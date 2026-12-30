"""utils/interactions_compat.py: an enum value Discord added before the
library did must not crash gateway event parsing ('components' embeds), and
a timer must not leave a pending asyncio task behind on every tick."""

import subprocess
import sys
from enum import Enum
from pathlib import Path

from utils.interactions_compat import _tolerant_missing


class _Kind(Enum):
    RICH = "rich"


_Kind._missing_ = classmethod(_tolerant_missing)


def test_unknown_string_becomes_a_stand_in_member():
    member = _Kind("components")
    assert isinstance(member, _Kind)
    assert member.value == "components"
    assert member.name == "UNKNOWN_COMPONENTS"


def test_known_values_are_unchanged():
    assert _Kind("rich") is _Kind.RICH


def test_non_strings_are_still_refused():
    try:
        _Kind(5)
    except ValueError:
        return
    raise AssertionError("expected ValueError")


# Runs in its own interpreter: conftest stubs parts of the app, and this has to
# exercise the real library with the real install().
_TIMER_SCRIPT = """
import asyncio
from interactions import IntervalTrigger, Task
from utils.interactions_compat import install
{install}
ticks = 0

@Task.create(IntervalTrigger(seconds=0.01))
async def tick():
    global ticks
    ticks += 1

async def main():
    tick.start()
    await asyncio.sleep(0.5)
    left = len(asyncio.all_tasks())
    tick.stop()
    await asyncio.sleep(0.05)
    before = ticks
    await asyncio.sleep(0.1)
    print(ticks, left, ticks - before)

asyncio.run(main())
"""


def _run_timer(install):
    out = subprocess.run(
        [sys.executable, "-c", _TIMER_SCRIPT.format(install=install)],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return map(int, out.stdout.split())


def test_timers_do_not_pile_up_pending_tasks():
    ticks, left, after_stop = _run_timer("install()")
    assert ticks > 10          # it still fires
    assert left <= 8           # main, the loop, waiter(s), a run in flight; never one per tick
    assert after_stop == 0     # and stop() still stops it


def test_the_library_still_needs_the_timer_fix():
    """Fails once the library fixes its own loop: drop ours then."""
    ticks, left, _ = _run_timer("")
    assert left > 10
