"""Quest reference data: the name behind each quest id (suggestion #258).

Account sync stores one row per player per quest in ``player_quest_states``,
keyed by the game's quest id, and nothing on the server knew what the ids
meant. ``data/quests.json`` is that map, taken from RuneLite's ``Quest`` enum
(the same list the plugin polls) by ``scripts/sync_quest_names.py``.

Two kinds of id are not in the map and they are not the same thing:

* **Retired** ids are ones the game no longer uses (a quest that was renumbered
  keeps its old rows forever, because a sync only writes the ids it polls).
  They are listed explicitly in the file and are dropped from lists *and*
  counts, or the renumbered quest would be counted twice.
* **Unknown** ids are quests newer than the file. They stay in the list with a
  null name and still count, so a new release understates nothing.

Each listed quest also has a **kind** (suggestion #272), from hand-kept lists in
the same file because RuneLite's enum does not carry one:

* ``quest``: what the game's quest count counts.
* ``miniquest``: counted on its own, never in the quest count.
* ``subquest``: the Recipe for Disaster parts. Listed (they show how far into
  RFD a player is) but in neither count; RFD itself is the quest.

Stdlib-only and free of ``db`` imports: the Data API process loads it too.
"""
from __future__ import annotations

import json
import os
from typing import Dict, FrozenSet, List, Mapping, Optional, Tuple

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "data", "quests.json")

STATE_NAMES = {0: "not_started", 1: "in_progress", 2: "finished"}

QUEST, MINIQUEST, SUBQUEST = "quest", "miniquest", "subquest"

#: (names, retired ids, list position of each named id, kind of each non-quest id)
_Reference = Tuple[Dict[int, str], FrozenSet[int], Dict[int, int], Dict[int, str]]
_reference: Optional[_Reference] = None


def _sort_key(name: str) -> str:
    """The in-game quest list's order: alphabetical, ignoring a leading article."""
    folded = name.lower()
    for article in ("the ", "a ", "an "):
        if folded.startswith(article):
            return folded[len(article):]
    return folded


def _load() -> _Reference:
    global _reference
    if _reference is None:
        names: Dict[int, str] = {}
        retired: FrozenSet[int] = frozenset()
        kinds: Dict[int, str] = {}
        try:
            with open(_PATH, encoding="utf-8") as fh:
                loaded = json.load(fh)
            for quest in loaded.get("quests", []):
                names[int(quest["id"])] = str(quest["name"])
            retired = frozenset(int(i) for i in loaded.get("retired", []))
            kinds = {int(i): MINIQUEST for i in loaded.get("miniquests", [])}
            kinds.update({int(i): SUBQUEST for i in loaded.get("subquests", [])})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            names, retired, kinds = {}, frozenset(), {}
        ordered = sorted(names, key=lambda i: (_sort_key(names[i]), i))
        _reference = (names, retired, {quest_id: n for n, quest_id in enumerate(ordered)}, kinds)
    return _reference


def quest_names() -> Dict[int, str]:
    """``quest_id -> name``; ``{}`` if the file is gone."""
    return _load()[0]


def retired_quest_ids() -> FrozenSet[int]:
    return _load()[1]


def quest_kind(quest_id: int) -> str:
    """``quest``, ``miniquest`` or ``subquest``; an id the file does not know is
    a quest."""
    return _load()[3].get(quest_id, QUEST)


def quest_list(states: Mapping[int, int]) -> List[dict]:
    """One player's ``{quest_id: state}`` as a sorted list of
    ``{"id", "name", "state", "kind"}``, state as its label.

    Retired ids and states outside 0-2 are dropped. Named quests come first in
    the game's order; ids the file does not know follow, by id, with a null
    name.
    """
    names, retired, position, kinds = _load()
    unknown_from = len(position)
    keyed = []
    for quest_id, state in states.items():
        label = STATE_NAMES.get(state)
        if label is None or quest_id in retired:
            continue
        # Unknown ids sort after every named quest, by id.
        keyed.append((position.get(quest_id, unknown_from + quest_id), quest_id, label))
    keyed.sort()
    return [{"id": quest_id, "name": names.get(quest_id), "state": label,
             "kind": kinds.get(quest_id, QUEST)}
            for _, quest_id, label in keyed]


def _blank_counts() -> Dict[str, int]:
    return {"not_started": 0, "in_progress": 0, "finished": 0}


def count_states(quests: List[dict]) -> Dict[str, object]:
    """Counts by state label for a ``quest_list`` result.

    The top-level counts are quests only, as the game counts them; miniquests
    are counted under ``"miniquests"``; RFD subquests are in neither
    (suggestion #272).
    """
    counts: Dict[str, object] = _blank_counts()
    mini = _blank_counts()
    for quest in quests:
        kind = quest.get("kind", QUEST)
        if kind == QUEST:
            counts[quest["state"]] += 1
        elif kind == MINIQUEST:
            mini[quest["state"]] += 1
    counts["miniquests"] = mini
    return counts
