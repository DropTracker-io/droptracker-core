"""Pure logic for account state snapshots: validation, decoding and diffing.

Deliberately stdlib-only and free of database access so it can be tested
directly (and under the unit-test conftest, which stubs ``db``). The route owns
persistence; everything that decides *what changed* lives here.

The diff exists to answer one question: which of these changes is worth telling
somebody about? That is harder than it looks, because the first snapshot from a
long-standing account looks identical to a player completing nine hundred things
at once.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

# ── Limits ───────────────────────────────────────────────────────────────────
# A snapshot is attacker-controllable, so every collection is capped before it
# reaches the database. The caps are far above any legitimate account.
MAX_ITEMS = 5000
MAX_QUESTS = 500
MAX_VARPS = 128
MAX_DIARY_TIERS = 100
MAX_SKILLS = 40

# OSRS experience is capped at 200m per skill; anything above is a bad client or
# a hostile one.
MAX_SKILL_XP = 200_000_000

# ── Event-suppression guards ─────────────────────────────────────────────────
# A player whose stored collection log is (nearly) empty and who suddenly
# reports many items has just done their first full read. Those items are years
# old; announcing them would be wrong and very loud.
LATE_INIT_KNOWN_ITEMS_MAX = 10
LATE_INIT_NEW_ITEMS_MIN = 10


def _coerce_int(value: Any) -> Optional[int]:
    """Int, or None when the value is not one. Bools are rejected deliberately —
    ``True`` is an int in Python and would silently become item id 1."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (TypeError, ValueError):
            return None
    return None


def parse_int_map(raw: Any, *, limit: int, min_key: int = 0,
                  min_value: Optional[int] = 0, max_value: Optional[int] = None) -> Dict[int, int]:
    """Normalises a JSON object into {int: int}, dropping anything malformed.

    JSON object keys are always strings, so the client's {itemId: quantity}
    arrives as {"995": 1}. Entries that cannot be coerced are skipped rather
    than failing the whole snapshot: one bad pair should not cost a player their
    entire sync.

    ``min_value=None`` disables the lower bound, which combat achievement varps
    need: the client sends a signed 32-bit int, so a varp whose top bit is set
    arrives negative. Rejecting those would silently discard 32 completed tasks
    per affected varp — data loss with no error anywhere.
    """
    if not isinstance(raw, dict):
        return {}

    out: Dict[int, int] = {}
    for key, value in raw.items():
        if len(out) >= limit:
            break
        k = _coerce_int(key)
        v = _coerce_int(value)
        if k is None or v is None:
            continue
        if k < min_key:
            continue
        if min_value is not None and v < min_value:
            continue
        if max_value is not None and v > max_value:
            continue
        out[k] = v
    return out


def parse_diary_tiers(raw: Any, *, limit: int = MAX_DIARY_TIERS) -> List[Tuple[int, int, int]]:
    """Normalises the diary tier list into (area_id, tier, completed) triples."""
    if not isinstance(raw, list):
        return []

    out: List[Tuple[int, int, int]] = []
    for entry in raw:
        if len(out) >= limit:
            break
        if not isinstance(entry, dict):
            continue
        area = _coerce_int(entry.get("area_id"))
        tier = _coerce_int(entry.get("tier"))
        completed = _coerce_int(entry.get("completed"))
        if area is None or tier is None or completed is None:
            continue
        if area < 0 or tier < 0 or completed < 0:
            continue
        out.append((area, tier, completed))
    return out


def parse_skills(raw: Any) -> Dict[str, int]:
    """Skill name -> xp, bounded by the game's own maximum."""
    if not isinstance(raw, dict):
        return {}

    out: Dict[str, int] = {}
    for name, xp in raw.items():
        if len(out) >= MAX_SKILLS:
            break
        if not isinstance(name, str) or not name.strip():
            continue
        value = _coerce_int(xp)
        if value is None or value < 0 or value > MAX_SKILL_XP:
            continue
        out[name.strip()[:32]] = value
    return out


MAX_KILL_COUNTS = 300
MAX_KILL_COUNT = 10_000_000


def parse_kill_counts(raw: Any) -> Dict[str, int]:
    """Boss name -> kill count, as RuneLite's Chat Commands plugin stored them
    on the player's client (plugin 6.1.30+). Names are kept as sent, lowered;
    turning them into metrics is ``utils.stat_snapshots.client_boss_scores``.
    Bounded like every other part of a snapshot: it is client input."""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, int] = {}
    for name, count in raw.items():
        if len(out) >= MAX_KILL_COUNTS:
            break
        if not isinstance(name, str) or not name.strip():
            continue
        value = _coerce_int(count)
        if value is None or value <= 0 or value > MAX_KILL_COUNT:
            continue
        out[name.strip().lower()[:64]] = value
    return out


def count_completed_combat_achievements(varps: Dict[int, int]) -> int:
    """Number of completed combat achievement tasks.

    A population count over the completion bits. Order-independent on purpose:
    mapping a bit back to a *specific* task additionally requires knowing the
    varp ordering and a task registry, and getting that wrong would mislabel
    achievements. Counting is correct without either.
    """
    total = 0
    for value in varps.values():
        if not value:
            continue
        # Mask to 32 bits *before* counting. The client sends a signed int, so a
        # varp with its top bit set arrives negative — skipping negatives (or
        # counting Python's infinite two's-complement representation) both give
        # the wrong answer.
        total += bin(value & 0xFFFFFFFF).count("1")
    return total


# What one completed task is worth, by tier. Fixed by the game: the tier
# thresholds move with every batch of new tasks, these never have.
CA_TASK_POINTS = {
    "Easy": 1,
    "Medium": 2,
    "Hard": 3,
    "Elite": 4,
    "Master": 5,
    "Grandmaster": 6,
}


def combat_achievement_points(varps: Dict[int, int],
                              tasks: Iterable[Dict[str, Any]]) -> Optional[int]:
    """Points the completed tasks in ``varps`` are worth, or None.

    ``tasks`` is the task registry: each entry's (varp, bit) records one task's
    completion and its tier sets the value. Checked against the total the game
    itself reports with every completion, this reproduced it exactly for 996
    of 1,075 players; the rest were the two readings being taken at different
    moments.

    None without a registry, which is not the same answer as 0: it means
    "cannot count", and a caller must not store it as a total.

    A registry that lags a game update only ever *under*counts — a task it has
    no entry for is simply not added — which is why a counted total may raise
    a stored one but never lower it (see ``db/ca_points.py``).
    """
    points = 0
    usable = False
    for task in tasks or ():
        varp = task.get("varp")
        bit = task.get("bit")
        if (not isinstance(varp, int) or isinstance(varp, bool)
                or not isinstance(bit, int) or isinstance(bit, bool)
                or not 0 <= bit < 32):
            continue
        usable = True
        # Masked for the same reason as the count above: signed 32-bit varps.
        if (varps.get(varp, 0) & 0xFFFFFFFF) & (1 << bit):
            points += CA_TASK_POINTS.get(task.get("tier"), 0)
    return points if usable else None


def completed_task_ids(varps: Dict[int, int],
                       tasks: Iterable[Dict[str, Any]]) -> Optional[List[int]]:
    """Registry ids (``index``) of the tasks whose bit is set in ``varps``.

    Same decoding as :func:`combat_achievement_points`, returning *which* tasks
    rather than what they are worth (ticket #574: a clan checks named tasks,
    e.g. the four behind an unlock that has no collection log slot). Sorted.
    None without a usable registry, for the same reason as the points: "cannot
    tell" is not "none done".
    """
    done: List[int] = []
    usable = False
    for task in tasks or ():
        varp, bit, task_id = task.get("varp"), task.get("bit"), task.get("index")
        if (not isinstance(varp, int) or isinstance(varp, bool)
                or not isinstance(bit, int) or isinstance(bit, bool)
                or not 0 <= bit < 32
                or not isinstance(task_id, int) or isinstance(task_id, bool)):
            continue
        usable = True
        if (varps.get(varp, 0) & 0xFFFFFFFF) & (1 << bit):
            done.append(task_id)
    return sorted(done) if usable else None


def new_collection_log_items(previous: Dict[int, int],
                             incoming: Dict[int, int]) -> List[int]:
    """Item ids present in the snapshot that we had no record of before."""
    return [item_id for item_id, qty in incoming.items()
            if qty > 0 and item_id not in previous]


def repair_name_derived_items(items: Dict[int, int], known_slots: set,
                              slot_by_name: Dict[str, int],
                              names: Dict[int, str]) -> int:
    """Move a name-derived unlock id onto the slot it was meant to be.

    A full collection log read reports ids straight from the game and is always
    right. A *single* unlock is announced by a chat message carrying only the
    item's name, which the plugin resolves against RuneLite's item cache — and
    that returns the earliest id sharing the name, which for a duplicated name
    is the wrong item. The collection log's Coal bag is 25627; the item cache
    answers 764.

    Those ids are real items with real names, so the unlock itself is not in
    doubt — only which id records it. Where the structure has exactly one slot
    of that name, the quantity goes there. Anything else is left alone: an id
    the structure cannot explain is more likely a game update we have not
    ingested than a mistake, and inventing a slot for it would be worse than
    storing it as reported.

    ``slot_by_name`` must already be restricted to unambiguous names — every
    Graceful piece and all the decorative armour sit on several slots at once,
    and a name cannot say which of them a player unlocked.

    Returns how many were moved. Mutates ``items``.
    """
    if not slot_by_name or not known_slots:
        return 0

    repaired = 0
    for item_id in [i for i in items if i not in known_slots]:
        slot_id = slot_by_name.get((names.get(item_id) or "").strip().lower())
        if slot_id is None or slot_id == item_id:
            continue
        # Quantities from this path are always 1 (an unlock, not a count), so a
        # real quantity already recorded for the slot must win.
        items[slot_id] = max(items.get(slot_id, 0), items.pop(item_id))
        repaired += 1
    return repaired


def is_late_collection_log_init(known_count: int, new_count: int) -> bool:
    """True when a batch of "new" items is really a first full read.

    Without this, the first person to open their collection log after enabling
    sync would generate hundreds of "new item!" events for items they obtained
    years ago.
    """
    return known_count < LATE_INIT_KNOWN_ITEMS_MAX and new_count > LATE_INIT_NEW_ITEMS_MIN


def newly_completed_quests(previous: Dict[int, int],
                           incoming: Dict[int, int]) -> List[int]:
    """Quests that went from not-finished to finished.

    A quest absent from ``previous`` is not treated as newly completed: we have
    simply never seen this player's quest list before.
    """
    QUEST_FINISHED = 2
    return [
        quest_id for quest_id, state in incoming.items()
        if state == QUEST_FINISHED
        and quest_id in previous
        and previous[quest_id] != QUEST_FINISHED
    ]


def improved_diary_tiers(previous: Dict[Tuple[int, int], int],
                         incoming: Iterable[Tuple[int, int, int]]) -> List[Tuple[int, int, int]]:
    """Diary tiers whose completed count increased since the last snapshot."""
    out = []
    for area_id, tier, completed in incoming:
        before = previous.get((area_id, tier))
        if before is not None and completed > before:
            out.append((area_id, tier, completed))
    return out


def _size(value: Any) -> int:
    """Length of a collection, 0 for anything else.

    Total by design. This feeds a log line, and the input is attacker-supplied:
    a plain ``len()`` on ``{"quests": 12345}`` raises, and a summary that can
    raise turns a successful sync into a 500 *after* it has already committed.
    """
    if isinstance(value, (dict, list, tuple, set, str)):
        return len(value)
    return 0


def snapshot_summary(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Compact, log-safe description of a snapshot.

    Sizes rather than contents: a snapshot is thousands of ids and logging it
    whole would be unreadable and needlessly revealing.
    """
    if not isinstance(snapshot, dict):
        return {}
    return {
        "source": snapshot.get("source"),
        "manifest": snapshot.get("manifest_version"),
        "skills": _size(snapshot.get("skills")),
        "quests": _size(snapshot.get("quests")),
        "ca_varps": _size(snapshot.get("ca_varps")),
        "diary_tiers": _size(snapshot.get("diary_tiers")),
        "items": _size(snapshot.get("items")),
        "clog_complete": bool(snapshot.get("clog_complete")),
    }


def serialize_varps(varps: Dict[int, int]) -> str:
    """Stable JSON for the stored varp blob, so equal state compares equal."""
    return json.dumps({str(k): v for k, v in sorted(varps.items())},
                      separators=(",", ":"))


def deserialize_varps(raw: Optional[str]) -> Dict[int, int]:
    """Stored varp blob back into {varp_id: value}; {} if unreadable."""
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    # min_value=None: varps are signed and legitimately negative.
    return parse_int_map(loaded, limit=MAX_VARPS, min_value=None)
