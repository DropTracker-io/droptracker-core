"""Per-item partial points on "each item counts once" tasks.

``config.partial_item_points`` on an ``all_of`` / ``any_of_distinct`` /
``assembly`` item task: with the event's partial-points setting on, a team
that ends the event without finishing the task is paid this many points for
each different listed item it collected, instead of the default share of the
task's points (services/event_partial_points.py). It never pays more than the
task itself. A finished task pays its task points as usual, so "1 point per
item, plus 10 for the full set" on a 12-item task is task points 22 with
``partial_item_points: 1``.

Stdlib only (like the other ``utils`` task helpers), so the task validator
and the unit tests import it without the services stack.
"""
from __future__ import annotations

from typing import Optional

from utils.task_progress import DISTINCT_ITEM_KINDS

CONFIG_KEY = "partial_item_points"
MIN_ITEM_POINTS = 1
MAX_ITEM_POINTS = 100_000


def applies(kind) -> bool:
    """Whether a list kind can carry the per-item value."""
    return kind in DISTINCT_ITEM_KINDS


def item_points(config) -> Optional[int]:
    """The stored per-item value, or None when the task has none (or it is
    garbage: the default share applies then)."""
    if not isinstance(config, dict):
        return None
    raw = config.get(CONFIG_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if MIN_ITEM_POINTS <= raw <= MAX_ITEM_POINTS else None


def valid(raw) -> bool:
    """Whether a submitted value is storable (None means "not set")."""
    if raw is None:
        return True
    return (isinstance(raw, int) and not isinstance(raw, bool)
            and MIN_ITEM_POINTS <= raw <= MAX_ITEM_POINTS)
