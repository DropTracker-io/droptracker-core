"""Our stat readings in Wise Old Man's response shapes.

The public API a clan's existing WOM tooling can be pointed at
(``data_api/routes/wom.py``) answers from ``player_stat_snapshots``; this
module is the part that knows what WOM's JSON looks like (documented at
docs.wiseoldman.net, read 2026-12-04). It touches no database and no network:
every function takes plain values and returns plain dicts, so a response can
be compared field by field with WOM's own in a test.

What a reading is, here: ``{"skills", "activities", "ranks", "taken_at",
"account_type"}`` with our own key names (``utils.stat_snapshots.reading_at``).
``skills`` uses our skill names (``runecraft``); ``activities`` holds bosses
and activities together under the hiscores' metric names, which are WOM's.

Where we cannot say what WOM would say, the value is the one WOM itself uses
for "unknown": ``-1`` for a rank, ``None`` for a country, ``False`` for
patron. The ranks of ``ehp`` and ``ehb`` are WOM's ranking of its own players,
so they are ``-1``.

A kill count, score or experience with no figure is ``0`` when the reading
came from the hiscores and ``-1`` when it did not. The hiscores now report a
real number for every entry, ranked or not, so "absent from a hiscores
reading" means none: WOM shows ``0`` there (98% of unranked bosses in a
329-member clan, 2026-12-05; it shows ``-1`` for the remaining few, which we
do not tell apart). A reading from the plugin alone knows only some bosses,
and the rest really are unknown.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional

OVERALL = "overall"

#: WOM's skills, in WOM's order. Ours differ in one name.
SKILLS = (
    "overall", "attack", "defence", "strength", "hitpoints", "ranged", "prayer", "magic",
    "cooking", "woodcutting", "fletching", "fishing", "firemaking", "crafting", "smithing",
    "mining", "herblore", "agility", "thieving", "slayer", "farming", "runecrafting",
    "hunter", "construction", "sailing",
)
_OUR_SKILL = {"runecrafting": "runecraft"}

ACTIVITIES = (
    "bounty_hunter_hunter", "bounty_hunter_rogue", "clue_scrolls_all", "clue_scrolls_beginner",
    "clue_scrolls_easy", "clue_scrolls_medium", "clue_scrolls_hard", "clue_scrolls_elite",
    "clue_scrolls_master", "last_man_standing", "pvp_arena", "soul_wars_zeal",
    "guardians_of_the_rift", "colosseum_glory", "collections_logged",
)

COMPUTED = ("ehp", "ehb")
PERIODS = {"five_min": 300, "day": 86400, "week": 7 * 86400, "month": 31 * 86400, "year": 365 * 86400}

#: Our account types as WOM's PlayerType. WOM has no group ironman type.
_PLAYER_TYPE = {
    "normal": "regular", "ironman": "ironman", "hardcore_ironman": "hardcore",
    "ultimate_ironman": "ultimate", "group_ironman": "regular",
    "hardcore_group_ironman": "regular", "unranked_group_ironman": "regular",
}
#: ...and as the name `utils.efficiency.algorithm_type` takes.
_UNKNOWN = -1


def iso(when: Optional[datetime]) -> Optional[str]:
    """WOM's date format: ``2022-10-24T00:00:00.000Z``. Our times are UTC."""
    if when is None:
        return None
    return when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"


def player_type(account_type: Optional[str]) -> str:
    return _PLAYER_TYPE.get(account_type or "", "unknown")


def metric_kind(metric: str, bosses: Iterable[str]) -> Optional[str]:
    """``skill`` / ``boss`` / ``activity`` / ``computed`` for a WOM metric
    name, or None for a name WOM does not have."""
    if metric in SKILLS:
        return "skill"
    if metric in COMPUTED:
        return "computed"
    if metric in ACTIVITIES:
        return "activity"
    if metric in set(bosses):
        return "boss"
    return None


def wom_skills(reading: Mapping[str, Any]) -> Dict[str, int]:
    """A reading's skills under WOM's names, without ``overall``. A skill we
    have no figure for is absent."""
    ours = reading.get("skills") or {}
    out = {}
    for skill in SKILLS:
        if skill == OVERALL:
            continue
        value = ours.get(_OUR_SKILL.get(skill, skill))
        if isinstance(value, int) and value >= 0:
            out[skill] = value
    return out


#: Scoring a reading costs milliseconds (the EHP algorithm), a whole clan
#: costs seconds, and most players' stats are the same from one request to
#: the next. Results are kept per process, keyed by the stats themselves.
_SCORE_CACHE_SIZE = 50_000
_score_cache: "OrderedDict[tuple, dict]" = OrderedDict()


def scored(reading: Mapping[str, Any], efficiency) -> dict:
    """Everything about a reading that needs the rate tables: the algorithm
    it is judged by, per-skill EHP, per-boss EHB, levels, totals.

    ``efficiency`` is ``utils.efficiency`` (passed in so this module imports
    nothing with side effects). The result is shared between callers with the
    same stats: treat it as read-only.
    """
    key, bosses, skills, kills = score_key(reading, efficiency)
    cached = cached_score(key)
    if cached is not None:
        return cached
    return remember_score(key, _score(reading, efficiency, bosses, skills, kills))


def score_key(reading: Mapping[str, Any], efficiency):
    """``(key, bosses, skills, kills)``: what a reading's score depends on.
    The key's first part changes when the rates file is reloaded, which
    retires everything scored under the old rates."""
    tables = efficiency.tables()
    bosses = list(tables["bosses"])
    skills = wom_skills(reading)
    activities = reading.get("activities") or {}
    kills = {boss: activities[boss] for boss in bosses if isinstance(activities.get(boss), int)}
    key = (id(tables), reading.get("account_type"), tuple(sorted(skills.items())), tuple(sorted(kills.items())))
    return key, bosses, skills, kills


def cached_score(key) -> Optional[dict]:
    cached = _score_cache.get(key)
    if cached is not None:
        _score_cache.move_to_end(key)
    return cached


def remember_score(key, result: dict) -> dict:
    _score_cache[key] = result
    if len(_score_cache) > _SCORE_CACHE_SIZE:
        _score_cache.popitem(last=False)
    return result


def _score(reading: Mapping[str, Any], efficiency, bosses, skills, kills) -> dict:
    build = efficiency.player_build(skills, kills)
    kind = efficiency.algorithm_type(reading.get("account_type"), build)
    algo = efficiency.algorithm(kind)
    ehp_map = algo.calculate_ehp_map(skills)
    ehb_map = algo.calculate_ehb_map(kills)
    levels = {skill: efficiency._level(xp) for skill, xp in skills.items()}
    return {
        "bosses": bosses, "skills": skills, "kills": kills, "build": build, "algorithm": kind,
        "ehp_map": ehp_map, "ehb_map": ehb_map, "levels": levels,
        "ehp": ehp_map[OVERALL], "ehb": sum(ehb_map.values()),
        "exp": sum(skills.values()),
        "total_level": sum(levels.get(skill, 1) for skill in SKILLS if skill != OVERALL),
        "combat_level": efficiency.combat_level({s: levels.get(s, 1) for s in (
            "attack", "strength", "defence", "ranged", "magic", "hitpoints", "prayer")}),
        "ttm": algo.calculate_ttm(skills, ehp_map[OVERALL]),
        "tt200m": algo.calculate_tt200m_all(skills, ehp_map[OVERALL]),
    }


def snapshot(wom_player_id: int, reading: Mapping[str, Any], score: Mapping[str, Any]) -> dict:
    """A reading as WOM's ``Snapshot``: every metric WOM has, ``-1`` where the
    hiscores gave nothing."""
    ranks = reading.get("ranks") or {}
    activities = reading.get("activities") or {}
    # Only a hiscores row carries ranks, so having them means the hiscores
    # were read and a missing figure is a real zero.
    missing = 0 if ranks else _UNKNOWN

    def rank(metric: str) -> int:
        value = ranks.get(_OUR_SKILL.get(metric, metric), ranks.get(metric))
        return value if isinstance(value, int) and value > 0 else _UNKNOWN

    skills = {}
    for skill in SKILLS:
        if skill == OVERALL:
            experience, level = (score["exp"] if score["skills"] else missing), score["total_level"]
        else:
            experience = score["skills"].get(skill, missing)
            level = score["levels"].get(skill, 1)
        skills[skill] = {"metric": skill, "ehp": score["ehp_map"].get(skill, 0), "rank": rank(skill),
                         "level": level, "experience": experience}
    bosses = {
        boss: {"metric": boss, "ehb": score["ehb_map"].get(boss, 0), "rank": rank(boss),
               "kills": score["kills"].get(boss, missing)}
        for boss in score["bosses"]
    }
    other = {}
    for activity in ACTIVITIES:
        value = activities.get(activity)
        other[activity] = {"metric": activity, "rank": rank(activity),
                           "score": value if isinstance(value, int) else missing}
    return {
        "id": _UNKNOWN,
        "playerId": wom_player_id,
        "createdAt": iso(reading.get("taken_at")),
        "importedAt": None,
        "data": {
            "skills": skills, "bosses": bosses, "activities": other,
            "computed": {
                "ehp": {"metric": "ehp", "value": score["ehp"], "rank": _UNKNOWN},
                "ehb": {"metric": "ehb", "value": score["ehb"], "rank": _UNKNOWN},
            },
        },
    }


def player(row: Mapping[str, Any], reading: Optional[Mapping[str, Any]],
           score: Optional[Mapping[str, Any]]) -> dict:
    """WOM's ``Player``. ``row`` is ``{wom_id, player_name, account_type,
    date_added}`` from ``players``; ``reading``/``score`` are the newest
    reading and its `scored`, or None for a player we have never read."""
    name = row.get("player_name") or ""
    account_type = (reading or {}).get("account_type") or row.get("account_type")
    return {
        "id": row.get("wom_id"),
        "username": name.lower(),
        "displayName": name,
        "type": player_type(account_type),
        "build": score["build"] if score else "main",
        "country": None,
        "status": "active",
        "patron": False,
        "exp": score["exp"] if score else 0,
        "ehp": score["ehp"] if score else 0,
        "ehb": score["ehb"] if score else 0,
        "ttm": score["ttm"] if score else 0,
        "tt200m": score["tt200m"] if score else 0,
        "registeredAt": iso(row.get("date_added")),
        "updatedAt": iso((reading or {}).get("checked_at") or (reading or {}).get("taken_at")),
        "lastChangedAt": iso((reading or {}).get("taken_at")),
        "lastImportedAt": None,
    }


def player_details(row: Mapping[str, Any], reading: Optional[Mapping[str, Any]],
                   score: Optional[Mapping[str, Any]]) -> dict:
    """WOM's ``PlayerDetails``: the player plus their latest snapshot."""
    out = player(row, reading, score)
    out["combatLevel"] = score["combat_level"] if score else 3
    out["archive"] = None
    out["annotations"] = []
    out["latestSnapshot"] = snapshot(row.get("wom_id"), reading, score) if reading and score else None
    return out


def _progress(start: float, end: float) -> dict:
    return {"gained": end - start, "start": start, "end": end}


def gains(start_at: datetime, end_at: datetime, first: Optional[Mapping[str, Any]],
          last: Optional[Mapping[str, Any]], efficiency) -> dict:
    """WOM's ``PlayerGains`` between two readings: the first inside the window
    and the newest at its end. With fewer than two readings every gain is 0
    and both ends are whatever we know, as WOM answers for a player it has one
    snapshot of."""
    if last is None:
        first = None
    if first is None:
        first = last
    snap_start = snapshot(0, first, scored(first, efficiency))["data"] if first else None
    snap_end = snapshot(0, last, scored(last, efficiency))["data"] if last else None

    def pair(kind: str, metric: str, field: str) -> dict:
        if snap_start is None or snap_end is None:
            return _progress(_UNKNOWN, _UNKNOWN) if field in ("rank",) else _progress(0, 0)
        return _progress(snap_start[kind][metric][field], snap_end[kind][metric][field])

    data: Dict[str, Dict[str, Any]] = {"skills": {}, "bosses": {}, "activities": {}, "computed": {}}
    reference = snap_end or snapshot(0, {}, scored({}, efficiency))["data"]
    for skill in reference["skills"]:
        data["skills"][skill] = {"metric": skill, "experience": pair("skills", skill, "experience"),
                                 "ehp": pair("skills", skill, "ehp"), "rank": pair("skills", skill, "rank"),
                                 "level": pair("skills", skill, "level")}
    for boss in reference["bosses"]:
        data["bosses"][boss] = {"metric": boss, "ehb": pair("bosses", boss, "ehb"),
                                "rank": pair("bosses", boss, "rank"), "kills": pair("bosses", boss, "kills")}
    for activity in reference["activities"]:
        data["activities"][activity] = {"metric": activity, "rank": pair("activities", activity, "rank"),
                                        "score": pair("activities", activity, "score")}
    for metric in COMPUTED:
        data["computed"][metric] = {"metric": metric, "value": pair("computed", metric, "value"),
                                    "rank": pair("computed", metric, "rank")}
    return {"startsAt": iso((first or {}).get("taken_at")), "endsAt": iso((last or {}).get("taken_at")),
            "data": data}


def metric_value(snapshot_data: Mapping[str, Any], metric: str, kind: str) -> dict:
    """One metric out of a snapshot's ``data``, as a group hiscores item."""
    if kind == "skill":
        item = snapshot_data["skills"][metric]
        return {"type": "skill", "rank": item["rank"], "level": item["level"], "experience": item["experience"]}
    if kind == "boss":
        item = snapshot_data["bosses"][metric]
        return {"type": "boss", "rank": item["rank"], "kills": item["kills"]}
    if kind == "activity":
        item = snapshot_data["activities"][metric]
        return {"type": "activity", "rank": item["rank"], "score": item["score"]}
    item = snapshot_data["computed"][metric]
    return {"type": "computed", "rank": item["rank"], "value": item["value"]}


def flat_value(snapshot_data: Mapping[str, Any], metric: str, kind: str) -> float:
    """The one number WOM tracks gains in for a metric."""
    if kind == "skill":
        return snapshot_data["skills"][metric]["experience"]
    if kind == "boss":
        return snapshot_data["bosses"][metric]["kills"]
    if kind == "activity":
        return snapshot_data["activities"][metric]["score"]
    return snapshot_data["computed"][metric]["value"]


def raw_value(reading: Mapping[str, Any], metric: str, kind: str) -> Optional[float]:
    """A skill's, boss's or activity's figure straight from a reading, the
    same number `flat_value` gives from its snapshot but without scoring the
    reading first. None for a computed metric, which has no raw figure."""
    missing = 0 if reading.get("ranks") else _UNKNOWN
    if kind == "skill":
        skills = wom_skills(reading)
        if metric == OVERALL:
            return sum(skills.values()) if skills else missing
        return skills.get(metric, missing)
    if kind in ("boss", "activity"):
        value = (reading.get("activities") or {}).get(metric)
        return value if isinstance(value, int) else missing
    return None


def gained_between(start: float, end: float) -> float:
    """What was gained between two figures. Nothing when either is unknown
    (``-1``): a start we never saw is not a start at zero, and reporting the
    whole figure as gained is the one answer certain to be wrong."""
    if start < 0 or end < 0:
        return 0
    return max(0, end - start)


def bulk_gained_metrics(first_data: Mapping[str, Any], last_data: Mapping[str, Any],
                        bosses: Iterable[str]) -> List[dict]:
    """The ``data`` list of one ``/groups/:id/bulk-gained`` row, one entry
    per metric."""
    out = []
    for metric in list(SKILLS) + list(bosses) + list(ACTIVITIES) + list(COMPUTED):
        kind = metric_kind(metric, bosses)
        start, end = flat_value(first_data, metric, kind), flat_value(last_data, metric, kind)
        out.append({"metric": metric, "gained": gained_between(start, end), "start": start, "end": end})
    return out
