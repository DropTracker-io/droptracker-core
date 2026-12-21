"""DropTracker Wrapped, Global: the whole site's year as one clan-shaped story.

Stored as the clan story of the site-wide group (id 2, which holds every
tracked player and is not a clan), so the website's clan pages and the video
renderer draw it unchanged. It is made by ``scripts/generate_wrapped_global.py``
and never by the clan batch: ``groups_with_months`` never lists group 2 (it
has no monthly cards) and ``generate_wrapped`` leaves it out of the clan rank.

Built from what we already store, with no Wise Old Man call:

* loot, drops, months, bosses and play hours: ``player_npc_hourly_totals``
  (one aggregate pass over the year, a few seconds);
* players: everyone with loot this year who has not hidden themselves;
* pets, deaths, rare moments, grinds, biggest drops: the clan helpers in
  services/wrapped_group.py, over that roster;
* skills: only players whose months the WOM backfill already stored, so the
  skills pages describe the players we measured, not every player.

Pages that only mean something for one clan (new clan log slots, events, the
clan rank and the persona, whose page reads "This year, the clan was") are
left out.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime
from typing import Optional

from services import recap
from services import wrapped as pw
from services import wrapped_group as wg

log = logging.getLogger(__name__)

GLOBAL_GROUP_ID = 2
GLOBAL_NAME = "Global"
GLOBAL_ICON = "https://www.droptracker.io/img/droptracker-small.gif"
GLOBAL_TRACK = "scape_santa"
# Pages the global story never shows (see the module docstring).
CLAN_ONLY_SLIDES = frozenset({"clan_log", "events", "event", "persona"})
TOP_NPCS = 6

# key, table, label: the year's counts and their award winners.
_COUNTS = (
    ("clog_slots", "collection", "Most log slots"),
    ("pets", "player_pets", "Most pets"),
    ("pbs", "personal_best", "Most personal bests"),
    ("cas", "combat_achievement", "Most combat achievements"),
    ("quests", "quest_completions", "Most quests"),
    ("deaths", "player_deaths", "Most deaths"),
)


def _hour_bounds(year: int, through: Optional[date]) -> tuple[str, str]:
    lo, hi = pw.year_bounds(year, through)
    return str(lo)[:10] + "-00", str(hi)[:10] + "-00"   # date_hour is YYYY-MM-DD-HH


def _hourly(session, year: int, through: Optional[date]) -> dict:
    """Everything the hourly totals give in two passes: by month, by hour of
    day and weekday, by boss and by player."""
    lo, hi = _hour_bounds(year, through)
    p = {"lo": lo, "hi": hi}
    by_month = wg._rows(session,
        "SELECT SUBSTRING(date_hour, 1, 7) AS m, SUM(total_value), SUM(drop_count), "
        "       COUNT(DISTINCT player_id) "
        "FROM player_npc_hourly_totals WHERE date_hour >= :lo AND date_hour < :hi GROUP BY m", p)
    by_slot = wg._rows(session,
        "SELECT SUBSTRING(date_hour, 1, 10) AS d, SUBSTRING(date_hour, 12, 2) AS h, SUM(drop_count) "
        "FROM player_npc_hourly_totals WHERE date_hour >= :lo AND date_hour < :hi GROUP BY d, h", p)
    npcs = wg._rows(session,
        "SELECT r.npc_id, MAX(n.npc_name), SUM(r.total_value) AS loot, SUM(r.drop_count), "
        "       COUNT(DISTINCT r.player_id) "
        "FROM player_npc_hourly_totals r LEFT JOIN npc_list n ON n.npc_id = r.npc_id "
        "WHERE r.date_hour >= :lo AND r.date_hour < :hi GROUP BY r.npc_id ORDER BY loot DESC LIMIT 40", p)
    players = wg._rows(session,
        "SELECT player_id, SUM(total_value) FROM player_npc_hourly_totals "
        "WHERE date_hour >= :lo AND date_hour < :hi GROUP BY player_id", p)
    by_hour, by_weekday = [0] * 24, [0] * 7
    for d, h, n in by_slot:
        n = int(n or 0)
        by_hour[int(h)] += n
        by_weekday[datetime.strptime(d, "%Y-%m-%d").weekday()] += n
    return {
        "months": [{"period": m, "loot": int(gp or 0), "drops": int(dr or 0), "players": int(pl or 0)}
                   for m, gp, dr, pl in sorted(by_month)],
        "by_hour": by_hour, "by_weekday": by_weekday,
        "npcs": [{"npc_id": int(i), "name": nm or f"NPC {i}", "loot": int(gp or 0),
                  "drops": int(dr or 0), "members": int(pl or 0)}
                 for i, nm, gp, dr, pl in npcs if i is not None],
        "players": {int(pid): int(gp or 0) for pid, gp in players if pid is not None},
    }


def _clan_cards(session, year: int) -> list[tuple[str, dict]]:
    """Every clan's stored monthly card: only read for biggest-drop
    candidates (the items worth BIG_ITEM_MIN or more somewhere)."""
    import json
    out = []
    for period, blob in wg._rows(session,
            "SELECT period, payload FROM recap_snapshots WHERE scope = :sc AND period LIKE :y",
            {"sc": recap.SCOPE_GROUP, "y": f"{year}-%"}):
        try:
            snap = json.loads(blob)
        except (TypeError, ValueError):
            continue
        out.append((period, {"top_items": snap.get("top_items") or [],
                             "biggest_drop": snap.get("biggest_drop") or {}}))
    return out


def _counts_and_awards(session, roster: list[int], year: int, through: Optional[date],
                       names: dict) -> tuple[dict, list[dict]]:
    lo, hi = pw.year_bounds(year, through)
    visible = set(roster)
    counts: dict = {}
    awards: list = []
    for key, table, label in _COUNTS:
        try:
            total = wg._rows(session, f"SELECT COUNT(*) FROM {table} "
                                      f"WHERE date_added >= :lo AND date_added < :hi", {"lo": lo, "hi": hi})
            top = wg._rows(session, f"SELECT player_id, COUNT(*) c FROM {table} "
                                    f"WHERE date_added >= :lo AND date_added < :hi "
                                    f"GROUP BY player_id ORDER BY c DESC LIMIT 25", {"lo": lo, "hi": hi})
        except Exception as exc:  # a table missing on some deployment
            session.rollback()
            log.warning("global wrapped: %s skipped: %r", table, exc)
            continue
        counts[key] = int(total[0][0] or 0) if total else 0
        winner = next(((int(p), int(c)) for p, c in top if p is not None and int(p) in visible), None)
        if winner and winner[1] >= wg.AWARD_MIN.get(key, 1):
            awards.append({"key": key, "label": label, "player_id": winner[0],
                           "name": names.get(winner[0]), "value": winner[1]})
    return counts, awards


def compute_global_wrapped(session, year: int, *, through: Optional[date] = None) -> Optional[dict]:
    hourly = _hourly(session, year, through)
    if not hourly["months"]:
        return None
    try:
        from web_api.common import hidden_player_ids
        hidden = set(hidden_player_ids())
    except Exception:
        hidden = set()
    loot_by_player = {p: gp for p, gp in hourly["players"].items() if gp > 0 and p not in hidden}
    roster = sorted(loot_by_player)
    names = recap._player_names(session, roster)
    try:
        from web_api.common import player_account_types
        account_types = player_account_types()
    except Exception:
        account_types = {}

    total_loot = sum(m["loot"] for m in hourly["months"])
    total_drops = sum(m["drops"] for m in hourly["months"])
    ranked = sorted(roster, key=lambda p: -loot_by_player[p])
    members = [{"player_id": pid, "name": names.get(pid), "loot": loot_by_player[pid],
                "share": round(loot_by_player[pid] / total_loot, 4) if total_loot else 0}
               for pid in ranked[:wg.TOP_MEMBERS]]
    by_month = [{"period": m["period"], "loot": m["loot"]} for m in hourly["months"]]
    peak = max(by_month, key=lambda m: m["loot"])
    top_npcs = hourly["npcs"]
    raid_loot = sum(n["loot"] for n in top_npcs
                    if any(k in (n.get("name") or "").lower() for k in pw.RAID_NAME_MARKERS))

    biggest = wg._biggest_drops(session, roster, _clan_cards(session, year), year, through, names)
    moments = wg._moments(session, roster, year, through, GLOBAL_GROUP_ID, names, account_types, {})
    pets = wg._pets(session, roster, year, through, names)
    grind = wg._grind(session, roster, year, through, names, account_types)
    deaths = wg._deaths(session, roster, year, through, names)
    from services import wrapped_skills
    skills = wrapped_skills.clan_skills(session, roster, year, through, names, hiscores={})
    counts, awards = _counts_and_awards(session, roster, year, through, names)

    by_hour = hourly["by_hour"]
    habits: dict = {}
    if sum(by_hour):
        habits = {"prime_hour": max(range(24), key=lambda h: by_hour[h]),
                  "night_share": round(sum(by_hour[h] for h in range(0, 5)) / sum(by_hour), 3),
                  "by_hour": by_hour, "timezone": "UTC",
                  "top_weekday": pw.WEEKDAY_NAMES[max(range(7), key=lambda d: hourly["by_weekday"][d])]}

    facts = {
        "global": True,
        "clan": {"id": GLOBAL_GROUP_ID, "name": GLOBAL_NAME, "icon_url": GLOBAL_ICON,
                 "members_total": len(roster), "members_active": len(roster),
                 "iron_members": sum(1 for p in roster if account_types.get(p) in wg.IRON_TYPES)},
        "loot": {
            "total": total_loot, "drops": total_drops, "by_month": by_month, "peak_month": peak,
            "biggest_drops": biggest, "top_items": [],
            "top_npcs": top_npcs[:TOP_NPCS],
            "raid_share": round(raid_loot / total_loot, 3) if total_loot else 0,
            "ehb": None, "item_floor": None, "item_floor_mixed": False, "months_missing": [],
        },
        "members": members, "moments": moments, "clan_log": {}, "pets": pets, "grind": grind,
        "deaths": deaths, "skills": skills, "achievements": counts, "awards": awards,
        "events": [], "habits": habits, "rank": None,
        # no "persona": the site schema takes it absent, not null, and its page is clan-only
    }
    wg._agree_with_deaths_page(facts)
    slides = [s for s in wg.build_slides(facts) if s["kind"] not in CLAN_ONLY_SLIDES]
    available = [s for s in wg.available_slides(facts) if s["kind"] not in CLAN_ONLY_SLIDES]
    return {
        "scope": wg.SCOPE_GROUP_WRAPPED,
        "version": wg.GROUP_WRAPPED_VERSION,
        "year": year,
        "through": (through or date(year, 12, 31)).isoformat(),
        "complete": through is None or through >= date(year, 12, 31),
        "subject": {"id": GLOBAL_GROUP_ID, "name": GLOBAL_NAME},
        "facts": facts,
        "slides": slides,
        "available": available,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
