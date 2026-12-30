"""Display aliases for NPC loot *sources* that players know by another name.

Some activities record their loot under container/reward NPCs rather than the
activity itself — Wintertodt drops land on ``Reward cart (Wintertodt)`` and
``Supply crate (Wintertodt)``; there is no ``npc_list`` row literally named
"Wintertodt". Players search for (and expect to see) "Wintertodt", so:

- read surfaces (item source lists, NPC search) can present one merged alias
  entry, carrying its real ``members`` so the UI keeps storing real names;
- write validation accepts the alias name and expands it to the member names
  (``expand_source_names``), so stored configs and the event engine keep
  matching drops by the *recorded* source name — the alias never leaks into a
  task config.

Intentionally dependency-free (importable from ``event_task_validation``,
whose test conftest stubs the whole ``services`` package).
"""
from __future__ import annotations

import re

#: Each group: the player-facing alias, a representative npc id (for the
#: icon), and the real ``npc_list`` names its drops are recorded under.
NPC_SOURCE_ALIASES: tuple[dict, ...] = (
    {
        "name": "Wintertodt",
        "npc_id": 13974,  # Reward cart (Wintertodt) — the icon representative
        "members": ("Reward cart (Wintertodt)", "Supply crate (Wintertodt)"),
    },
    {
        # The game counts one Moons of Peril kill per chest, and that chest is
        # the only name its loot and kill count are recorded under. The three
        # bosses have npc_list rows that nothing ever lands on, so a race on
        # "Blood Moon" tracked no kills at all (suggestion #312).
        "name": "Moons of Peril",
        "npc_id": 13740,  # Lunar Chest
        "members": ("Lunar Chest",),
        "stands_for": ("Blood Moon", "Blue Moon", "Eclipse Moon"),
    },
)

#: CDN base for NPC icons. Duplicated (not imported) to keep this module
#: dependency-free — `items.py`/`search.py` each define their own the same way.
_IMG_BASE = "https://www.droptracker.io/img"

_BY_ALIAS = {g["name"].lower(): g for g in NPC_SOURCE_ALIASES}
#: Names that are part of an alias but record nothing themselves.
_BY_DEAD_NAME = {n.lower(): g for g in NPC_SOURCE_ALIASES for n in g.get("stands_for") or ()}
_BY_MEMBER = {m.lower(): g for g in NPC_SOURCE_ALIASES for m in g["members"]}


def alias_group_by_name(name) -> dict | None:
    """The alias group whose display name is ``name`` (case-insensitive)."""
    return _BY_ALIAS.get(str(name or "").strip().lower())


def alias_group_for_member(name) -> dict | None:
    """The alias group containing real NPC ``name``, if any."""
    return _BY_MEMBER.get(str(name or "").strip().lower())


#: Doom of Mokhaiotl: every drop and the kill count are recorded on the boss
#: itself. The per-level rows ("Doom of Mokhaiotl (Level: 3)", "(Level: 8+)")
#: only ever hold delve personal bests (utils/doom_delve.py).
DOOM_BOSS_NAME = "Doom of Mokhaiotl"
#: The game's Doom kill count is deep delves completed: clearing level 8 and
#: each level past it adds one; levels 1-7 never do (OSRS wiki, 2026-12-18).
DOOM_FIRST_KC_LEVEL = 8
DOOM_KC_HINT = "Kill count: one per delve level 8 or deeper cleared"
DOOM_LEVEL_HINT = "Personal bests only. Loot and kill count are on Doom of Mokhaiotl"
_DOOM_LEVEL_RE = re.compile(
    r"^\s*doom of mokhaiotl\s*\(\s*level\s*:?\s*(\d+)\s*(\+?)\s*\)\s*$", re.IGNORECASE)


def doom_level(name) -> int | None:
    """The delve level a Doom per-level NPC name stands for ("8+" -> 9), or
    None for any other name, the boss itself included."""
    match = _DOOM_LEVEL_RE.match(str(name or ""))
    if not match:
        return None
    level = int(match.group(1))
    return level + 1 if match.group(2) else level


def npc_hint(name) -> str | None:
    """A one-line note the task builder shows beside an NPC, or None."""
    if str(name or "").strip().lower() == DOOM_BOSS_NAME.lower():
        return DOOM_KC_HINT
    if doom_level(name) is not None:
        return DOOM_LEVEL_HINT
    return None


def expand_source_names(name) -> list[str]:
    """Alias display name -> its member (real) NPC names; else ``[name]``.

    Write-side helper: validators canonicalize each expanded name against
    ``npc_list``, so configs only ever store recorded source names. A Doom
    per-level name expands to the boss, the only name its loot and kill count
    are recorded under (callers that need levels, like PB tasks, don't expand).
    """
    group = alias_group_by_name(name) or _BY_DEAD_NAME.get(str(name or "").strip().lower())
    if group:
        return list(group["members"])
    if doom_level(name) is not None:
        return [DOOM_BOSS_NAME]
    return [str(name)]


def records_nothing(name) -> bool:
    """A name to leave out of the NPC pickers: its alias is what is tracked."""
    return str(name or "").strip().lower() in _BY_DEAD_NAME


def alias_search_entries(query: str) -> list[dict]:
    """Synthetic ``{id, name, icon_url, tracked}`` autocomplete rows for aliases
    matching ``query`` (substring, case-insensitive) — prepended to NPC search
    results so "winter…" surfaces "Wintertodt" as a first-class pick, rendering
    with the same fields as real NPC rows. ``tracked`` is always True: an alias
    only exists because an activity's loot is recorded under its member NPCs, so
    it is a real tracked source by construction."""
    q = str(query or "").strip().lower()
    if len(q) < 2:
        return []
    return [
        {
            "id": g["npc_id"],
            "name": g["name"],
            "icon_url": f"{_IMG_BASE}/npcdb/{g['npc_id']}.png",
            "tracked": True,
        }
        for g in NPC_SOURCE_ALIASES
        if any(q in n.lower() for n in (g["name"], *(g.get("stands_for") or ())))
        or (g.get("stands_for") and any(q in m.lower() for m in g["members"]))
    ]
