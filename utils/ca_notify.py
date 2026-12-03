"""Which combat achievements a group posts (suggestion #269).

``ca_notify_mode`` = ``all`` (default, or unset): every task at or above the
group's minimum tier, as before. ``tier_unlocks``: only the task that takes a
member into a new reward tier (Elite, Master...), with the minimum tier read
against the tier reached rather than the task's own tier, so "Elite and up"
means "tell us when someone reaches Elite, Master or Grandmaster".

The tier reached is worked out in ``data/submissions/ca.py`` with
``services.ca_tiers.unlocked_tier``.
"""

from __future__ import annotations

NOTIFY_MODE_KEY = "ca_notify_mode"
NOTIFY_MODES = ("all", "tier_unlocks")

TIER_ORDER = ("easy", "medium", "hard", "elite", "master", "grandmaster")


def notify_mode(value) -> str:
    """The stored mode as a known one; ``all`` when unset or unknown."""
    mode = str(value or "").strip().lower()
    return mode if mode in NOTIFY_MODES else "all"


def tier_unlock_wanted(completed_tier, min_tier) -> bool:
    """Whether a ``tier_unlocks`` group posts a completion that reached
    ``completed_tier`` (None when it reached none). An unset or unknown
    minimum lets every tier through."""
    reached = str(completed_tier or "").strip().lower()
    if reached not in TIER_ORDER:
        return False
    floor = str(min_tier or "").strip().lower()
    if floor not in TIER_ORDER:
        return True
    return TIER_ORDER.index(reached) >= TIER_ORDER.index(floor)
