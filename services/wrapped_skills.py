"""Skills for Wrapped: XP gained, skills trained, levels, new 99s, maxes.

Read only from data we already hold, never from WOM at story time:

* ``recap_wom_gains.metrics``: per player per month, every metric WOM moved,
  as ``[gained, start, end]`` (services/recap_ehb.py). Filled monthly by the
  recap harvest, and for earlier months by scripts/backfill_wom_year.py.
* current levels, for "who maxed": the clan's stored WOM hiscores (written by
  the backfill) or the plugin's own ``player_exp`` row.

Coverage is whoever WOM tracked: a member WOM never snapshotted in a month has
no row for it, which reads as unknown, never as zero.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from typing import Iterable, Optional

from sqlalchemy import bindparam, text

# The 24 skills (Sailing from 2025-11). WOM slug -> label.
SKILLS = {
    "attack": "Attack", "defence": "Defence", "strength": "Strength", "hitpoints": "Hitpoints",
    "ranged": "Ranged", "prayer": "Prayer", "magic": "Magic", "cooking": "Cooking",
    "woodcutting": "Woodcutting", "fletching": "Fletching", "fishing": "Fishing",
    "firemaking": "Firemaking", "crafting": "Crafting", "smithing": "Smithing",
    "mining": "Mining", "herblore": "Herblore", "agility": "Agility", "thieving": "Thieving",
    "slayer": "Slayer", "farming": "Farming", "runecrafting": "Runecrafting",
    "hunter": "Hunter", "construction": "Construction", "sailing": "Sailing",
}
# player_exp names one column differently.
_EXP_COLUMNS = {**{k: k for k in SKILLS}, "runecrafting": "runecraft"}

TOP_SKILLS = 8
TOP_PEOPLE = 5
NINETY_NINES_SHOWN = 10


def _xp_table() -> list[int]:
    out, points = [0, 0], 0
    for lvl in range(1, 99):
        points += int(lvl + 300 * 2 ** (lvl / 7))
        out.append(points // 4)
    return out   # out[L] = XP for level L, L in 1..99


_XP = _xp_table()
XP_99 = _XP[99]   # 13,034,431


def level_for_xp(xp: int) -> int:
    if xp is None or xp < 0:
        return 0
    lo, hi = 1, 99
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _XP[mid] <= xp:
            lo = mid
        else:
            hi = mid - 1
    return lo


def monthly_metrics(session, player_ids: Iterable[int], months: list[str]) -> dict:
    """``{player_id: {period: {metric: [gained, start, end]}}}``."""
    ids = sorted({int(p) for p in player_ids})
    if not ids or not months:
        return {}
    rows = session.execute(
        text("SELECT player_id, period, metrics FROM recap_wom_gains "
             "WHERE player_id IN :ids AND period IN :ps AND metrics IS NOT NULL")
        .bindparams(bindparam("ids", expanding=True), bindparam("ps", expanding=True)),
        {"ids": ids, "ps": months}).fetchall()
    out: dict = defaultdict(dict)
    for pid, period, raw in rows:
        try:
            m = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            continue
        if m:
            out[int(pid)][period] = m
    return dict(out)


def player_year(months: dict) -> dict:
    """One player's year from their months: XP by skill, levels gained, and
    every 99 reached (with the month)."""
    xp_by_skill: dict = defaultdict(int)
    first_start: dict = {}
    last_end: dict = {}
    nines: list = []
    overall = 0
    for period in sorted(months):
        for metric, vals in months[period].items():
            if not isinstance(vals, list) or len(vals) != 3:
                continue
            gained, start, end = vals
            if metric == "overall":
                overall += int(gained or 0)
                continue
            if metric not in SKILLS:
                continue
            xp_by_skill[metric] += int(gained or 0)
            first_start.setdefault(metric, start)
            last_end[metric] = end
            if start is not None and end is not None and 0 <= start < XP_99 <= end:
                nines.append((metric, period))
    levels = 0
    for metric, end in last_end.items():
        start = first_start.get(metric)
        if start is None or start < 0 or end is None:
            continue
        levels += max(0, level_for_xp(int(end)) - level_for_xp(int(start)))
    return {"xp": overall or sum(xp_by_skill.values()), "by_skill": dict(xp_by_skill),
            "levels": levels, "nines": nines}


def maxed_now(pid: int, hiscores: dict, exp_rows: dict) -> Optional[bool]:
    """All 24 skills at 99 right now, from WOM levels or the plugin's XP.
    None when we hold neither."""
    entry = (hiscores or {}).get(pid)
    if entry and entry.get("skills"):
        skills = entry["skills"]
        return all(int((skills.get(s) or [0, 0])[0] or 0) >= XP_99 for s in SKILLS)
    row = (exp_rows or {}).get(pid)
    if row:
        return all(int(row.get(_EXP_COLUMNS[s]) or 0) >= XP_99 for s in SKILLS)
    return None


def _exp_rows(session, ids: list[int]) -> dict:
    if not ids:
        return {}
    cols = ", ".join(sorted(set(_EXP_COLUMNS.values())))
    rows = session.execute(
        text(f"SELECT player_id, {cols} FROM player_exp WHERE player_id IN :ids")
        .bindparams(bindparam("ids", expanding=True)), {"ids": ids}).mappings().all()
    return {int(r["player_id"]): dict(r) for r in rows}


def summarize_clan(per_player: dict, names: dict, hiscores: dict, exp_rows: dict) -> dict:
    """The clan's skilling year from ``{pid: {period: metrics}}``."""
    if not per_player:
        return {}
    years = {pid: player_year(months) for pid, months in per_player.items()}
    years = {pid: y for pid, y in years.items() if y["xp"] > 0}
    if not years:
        return {}
    months_seen = sorted({p for m in per_player.values() for p in m})
    skill_xp: dict = defaultdict(int)
    skill_top: dict = {}
    for pid, y in years.items():
        for skill, xp in y["by_skill"].items():
            skill_xp[skill] += xp
            if xp > skill_top.get(skill, (None, 0))[1]:
                skill_top[skill] = (pid, xp)
    skills = [{"skill": SKILLS[s], "slug": s, "xp": xp,
               "top": {"name": names.get(skill_top[s][0]), "xp": skill_top[s][1]}}
              for s, xp in sorted(skill_xp.items(), key=lambda kv: -kv[1])[:TOP_SKILLS] if xp > 0]
    by_xp = sorted(years, key=lambda p: -years[p]["xp"])
    top_xp = []
    for pid in by_xp[:TOP_PEOPLE]:
        y = years[pid]
        best = max(y["by_skill"].items(), key=lambda kv: kv[1])[0] if y["by_skill"] else None
        top_xp.append({"name": names.get(pid), "xp": y["xp"],
                       "top_skill": SKILLS.get(best) if best else None})
    by_levels = sorted((p for p in years if years[p]["levels"] > 0), key=lambda p: -years[p]["levels"])
    nines = sorted(((pid, s, period) for pid, y in years.items() for s, period in y["nines"]),
                   key=lambda r: r[2])
    nine_skill = defaultdict(int)
    for _pid, s, _p in nines:
        nine_skill[s] += 1
    maxed = []
    for pid, y in years.items():
        if not y["nines"]:
            continue
        if maxed_now(pid, hiscores, exp_rows):
            maxed.append({"name": names.get(pid), "month": max(p for _s, p in y["nines"])})
    maxed.sort(key=lambda m: m["month"])
    return {
        "months": months_seen,
        "measured": len(years),
        "xp": sum(y["xp"] for y in years.values()),
        "skills": skills,
        "top_xp": top_xp,
        "levels": sum(y["levels"] for y in years.values()),
        "top_levels": [{"name": names.get(p), "levels": years[p]["levels"]} for p in by_levels[:3]],
        "new_99s": {
            "count": len(nines),
            "top_skill": SKILLS[max(nine_skill, key=nine_skill.get)] if nine_skill else None,
            "list": [{"name": names.get(pid), "skill": SKILLS[s], "month": p}
                     for pid, s, p in nines[-NINETY_NINES_SHOWN:]],
        },
        "maxed": maxed,
    }


def _months(year: int, through: Optional[date]) -> list[str]:
    last = 12 if through is None else through.month
    return [f"{year}-{m:02d}" for m in range(1, last + 1)]


def clan_skills(session, roster: list[int], year: int, through: Optional[date],
                names: dict, *, hiscores: Optional[dict] = None) -> dict:
    per = monthly_metrics(session, roster, _months(year, through))
    if not per:
        return {}
    candidates = [pid for pid, months in per.items()
                  if any(0 <= (v[1] if v[1] is not None else -1) < XP_99 <= (v[2] or 0)
                         for m in months.values() for k, v in m.items() if k in SKILLS)]
    exp = _exp_rows(session, [p for p in candidates if p not in (hiscores or {})])
    return summarize_clan(per, names, hiscores or {}, exp)


def player_skills(session, player_id: int, year: int, through: Optional[date]) -> dict:
    """The same, for one player's own story."""
    per = monthly_metrics(session, [player_id], _months(year, through)).get(int(player_id))
    if not per:
        return {}
    y = player_year(per)
    if y["xp"] <= 0:
        return {}
    exp = _exp_rows(session, [player_id]) if y["nines"] else {}
    top = sorted(y["by_skill"].items(), key=lambda kv: -kv[1])[:3]
    return {
        "months": sorted(per),
        "xp": y["xp"],
        "levels": y["levels"],
        "skills": [{"skill": SKILLS[s], "slug": s, "xp": xp} for s, xp in top if xp > 0],
        "new_99s": [{"skill": SKILLS[s], "month": p} for s, p in sorted(y["nines"], key=lambda r: r[1])],
        "maxed": bool(y["nines"]) and bool(maxed_now(int(player_id), {}, exp)),
    }
