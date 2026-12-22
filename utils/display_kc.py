"""Kill counts shown on posts for monsters the game announces no count for.

The game prints a "kill count is" line for bosses only. For anything else the
plugin (6.1.35+) sends the best figure it has as ``display_kc``, with
``display_kc_exact`` saying whether it is the game's own (the Slayer Kill Log,
opened since login) or a guess (RuneLite's Loot Tracker, or an older reading of
the log). A guess misses kills made on mobile or another computer.

It is for posts only. It must never reach ``drops.kill_count``, milestones,
stored kill counts, events or raid dedupe: as a real count these guesses put
players above their hiscores (plugin 8776167). Keep it in its own keys.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

#: Group setting: also show the guesses, marked "~". Off by default.
SHOW_ESTIMATED_KC_KEY = "show_estimated_kc"

_MAX_KC = 10_000_000


def _count(value: Any) -> Optional[int]:
    try:
        count = int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return count if 0 < count <= _MAX_KC else None


def display_kc_fields(submission: Mapping[str, Any]) -> Dict[str, Any]:
    """The two keys to carry onto a notification, or {} when none was sent."""
    count = _count(submission.get("display_kc"))
    if count is None:
        return {}
    return {
        "display_kc": count,
        "display_kc_exact": str(submission.get("display_kc_exact")).strip().lower() == "true",
    }


def kc_for_post(kill_count: Any, data: Mapping[str, Any], show_estimates) -> Any:
    """What a post shows as the kill count, or None for nothing.

    A real count always wins and is returned untouched. ``show_estimates`` is
    called only when the answer depends on it.
    """
    if _count(kill_count) is not None:
        return kill_count
    count = _count(data.get("display_kc"))
    if count is None:
        return None
    if data.get("display_kc_exact") is True:
        return f"{count:,}"
    return f"~{count:,}" if show_estimates() else None
