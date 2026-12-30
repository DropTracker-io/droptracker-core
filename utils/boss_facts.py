"""What a Boss of the Week form needs to know about a boss (suggestion #312):
whether more than one player can fight it, and the times the game itself sets
for it in Combat Achievements. Stdlib + utils only."""
from __future__ import annotations

import re
from typing import Iterable, Optional

from utils.npc_names import npc_match_key

#: Bosses only one player can fight at a time, so a bonus for clanmates in the
#: kill can never pay. Only ones that are certain: a boss missing here merely
#: keeps the option. Recorded team sizes can't tell (Nex is logged as solo).
SOLO_BOSSES = frozenset(npc_match_key(n) for n in (
    "Alchemical Hydra", "Amoxliatl", "Araxxor", "Barrows", "Brutus", "Bryophyta",
    "Doom of Mokhaiotl", "Duke Sucellus", "Fortis Colosseum", "Fragment of Seren",
    "Galvek", "Glough", "Grotesque Guardians", "Hespori", "Lunar Chest", "Mad Angel",
    "Maggot King", "Moons of Peril", "Obor", "Phantom Muspah", "Phosani's Nightmare",
    "Shellbane gryphon", "Skotizo", "The Corrupted Gauntlet", "The Gauntlet",
    "The Leviathan", "The Mimic", "The Whisperer", "TzKal-Zuk", "TzTok-Jad",
    "Vardorvis", "Vorkath", "Zulrah",
))

#: Combat Achievement names that no fold reaches.
_MONSTER_KEYS = {
    npc_match_key("Chambers of Xeric: CM"): npc_match_key("Chambers of Xeric Challenge Mode"),
}


def solo_only(npcs: Iterable[str]) -> bool:
    keys = [npc_match_key(n) for n in npcs]
    return bool(keys) and all(k in SOLO_BOSSES for k in keys)


def monster_key(name) -> str:
    key = npc_match_key(name)
    return _MONSTER_KEYS.get(key, key)


_TIME = (r"(?:(?P<clock>\d{1,2}:\d{2})(?: minutes?)?"
         r"|(?P<min>\d+) minutes?(?: and)?(?: (?P<sec>\d+) seconds?)?"
         r"|(?P<only>\d+) seconds?)")
# The whole sentence has to fit: "within 10 seconds of the first one dying" or
# "Kill Araxxor 4 times in 10:00" is not a time for one kill.
_KILL_TIME_RE = re.compile(
    r"^(?:kill|complete|defeat) (?:a |the )?(?P<what>.+?)"
    r" (?:in less than|in under|within|in|in an average time of under|with a total time of"
    r"|with an overall time of less than) " + _TIME +
    r"(?: or less)?(?: over your last \w+ kills)?(?:,? without a slayer task)?"
    r"(?: with (?P<few>\w+) or fewer players)?\.?$", re.IGNORECASE)
_NOT_ONE_KILL_RE = re.compile(
    r"\b(?:all|first|second|third|fifth|two|three|times|kills|levels?|wave|room)\b", re.IGNORECASE)
_TEAM_RE = re.compile(r"\s*\((solo|duo|trio|\d-scale)\)", re.IGNORECASE)


def kill_time(description) -> Optional[tuple]:
    """``(milliseconds, team)`` for "Kill Vorkath in less than 54 seconds.", or
    None when the task isn't a time for one kill. ``team`` is "Trio",
    "5-scale", "5 or fewer" … or None."""
    m = _KILL_TIME_RE.match(" ".join(str(description or "").split()))
    if m is None:
        return None
    what = m.group("what")
    team = _TEAM_RE.search(what)
    bare = _TEAM_RE.sub("", what)
    if _NOT_ONE_KILL_RE.search(bare) or re.search(r"\b\d+\b", bare):
        return None
    if m.group("clock"):
        minutes, seconds = m.group("clock").split(":")
        ms = (int(minutes) * 60 + int(seconds)) * 1000
    elif m.group("min"):
        ms = (int(m.group("min")) * 60 + int(m.group("sec") or 0)) * 1000
    else:
        ms = int(m.group("only")) * 1000
    label = team.group(1).capitalize() if team else None
    if m.group("few"):
        label = f"{m.group('few').lower()} or fewer"
    return ms, label


def kill_times(records: Iterable[dict], npcs: Iterable[str]) -> list:
    """The Combat Achievement times of ``npcs``, slowest first per boss:
    ``[{"npc", "tier", "team", "ms"}]``."""
    by_key: dict = {}
    for name in npcs:
        by_key.setdefault(monster_key(name), name)
    out = []
    for rec in records:
        npc = by_key.get(monster_key(rec.get("monster")))
        found = kill_time(rec.get("description")) if npc else None
        if found:
            out.append({"npc": npc, "tier": str(rec.get("tier") or ""),
                        "team": found[1], "ms": found[0]})
    order = {name: i for i, name in enumerate(by_key.values())}
    return sorted(out, key=lambda r: (order[r["npc"]], -r["ms"]))


_POINT_STEPS = (5, 10, 15, 20, 25, 30, 40, 50, 60, 75, 100, 125, 150, 200, 250)


def suggested_points(rate) -> int:
    """Bonus points for a drop seen once in ``1/rate`` kills, on a race paying a
    point per kill. The square root keeps a rare drop worth chasing without one
    lucky kill deciding the race: 1 in 512 pays 25, 1 in 5,000 pays 75."""
    if not rate or rate <= 0:
        return 25
    want = (1 / float(rate)) ** 0.5
    return min(_POINT_STEPS, key=lambda step: (abs(step - want), step))
