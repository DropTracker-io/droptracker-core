"""Display order of a Loot Sweep event's sets.

A set is one ``loot_sweep`` task. Organisers drag sets into the order they
want the board to read in; that order is stored as ``position`` inside each
task's own config JSON (no schema change), and sets without one follow, in
creation order. The task form never echoes ``position``, so an edit carries it
over (``event_admin._keep_system_markers``), and a copy saved to the library
drops it (``events.save_task_to_library``).

Pure: callers pass ORM rows (or anything with ``id`` and ``config``).
"""

from __future__ import annotations

import json

POSITION_KEY = "position"


def _config_dict(raw) -> dict | None:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def position_of(raw_config) -> int | None:
    """The stored position, or None when the set has never been ordered."""
    cfg = _config_dict(raw_config)
    if not cfg:
        return None
    pos = cfg.get(POSITION_KEY)
    if isinstance(pos, bool) or not isinstance(pos, int):
        return None
    return pos


def ordered(tasks) -> list:
    """Sets in board order: positioned ones by position, then the rest by id."""
    def key(task):
        pos = position_of(task.config)
        return (pos is None, pos if pos is not None else 0, task.id)

    return sorted(tasks, key=key)


def with_position(raw_config, position: int) -> str:
    """The config JSON with ``position`` set (other keys untouched)."""
    cfg = dict(_config_dict(raw_config) or {})
    cfg[POSITION_KEY] = int(position)
    return json.dumps(cfg)


def reorder(tasks, task_ids) -> list:
    """The full new order: ``task_ids`` first (unknown ids ignored, repeats
    dropped), then every set they left out, in its current order. Returns the
    task rows; the caller writes ``with_position(task.config, i)``."""
    by_id = {t.id: t for t in tasks}
    out, seen = [], set()
    for tid in task_ids:
        if tid in by_id and tid not in seen:
            out.append(by_id[tid])
            seen.add(tid)
    out.extend(t for t in ordered(tasks) if t.id not in seen)
    return out
