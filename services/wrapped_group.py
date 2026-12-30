"""Clan Wrapped: one clan's year as a story, the group twin of services/wrapped.

Built the same way as the player story: facts first, then the slides chosen
from them. Most of the year comes from the stored monthly group recaps
(``recap.compute_group_month``), folded; a missing closed month is computed
and stored on the way. On top of the fold, read live:

* **Moments**: the clan's rarest collection log drops of the year, with
  ironman and first-ever flags. One indexed scan of the year's rare drops,
  shared by every clan in a batch run.
* **Events**: what the clan ran or entered (services/wrapped_events).
* **Clan log firsts**: slots the clan had never had before this year.
* **Members**: exact year loot per member from the monthly Redis totals.

Stored as a ``recap_snapshots`` row (scope ``group_wrapped``, period = year).
The annual clan rank is a post-pass across every clan (``apply_ranks``).
"""
from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from datetime import date, datetime
from typing import Iterable, Optional

from sqlalchemy import bindparam, text

from services import recap
from services import wrapped as pw

log = logging.getLogger("services.wrapped_group")

SCOPE_GROUP_WRAPPED = "group_wrapped"
GROUP_WRAPPED_VERSION = 1

# A clan story needs a year with some life in it.
MIN_GROUP_DROPS = 1000
MIN_ACTIVE_MEMBERS = 3
MAX_SLIDES = 22

# Moments: rare collection log drops.
RARE_MAX_PROB = 1 / 500          # rare from every source it drops from
RAID_NPC_IDS = {13695, 13696, 13699, 13958, 13959, 13961, 13970, 14150}
RAID_PURPLE_DIVISOR = 20.0       # raid tables store the share of a purple roll
MOMENTS_KEPT = 8
MOMENTS_PER_PLAYER = 1
MEGA_BASE = 6.0
# Ironman drops are a better story, not a different league: a small lift, and
# never more than half the reel (IRON_SHARE), so a main's Twisted bow and an
# ironman's Shadow sit side by side.
IRON_BONUS = 0.5
IRON_SHARE = 0.5
RARITY_CAP = 4.0
# Items players treat as the rarest in the game, whatever the table math says.
# Raid uniques are understated by the purple-share division above and clue
# rewards by per-casket odds, so these always qualify and rank first.
MEGA_RARE_NAMES = (
    "Twisted bow", "Elder maul", "Kodai insignia", "Scythe of vitur (uncharged)",
    "Tumeken's shadow (uncharged)",
)
MEGA_RARE_PREFIXES = ("3rd age ",)
# One moment per item: three clan Twisted bows make one great moment and two
# repeats, and the reel is better with the next rarest thing instead.
MOMENTS_PER_ITEM = 1
IRON_TYPES = {
    "ironman", "ultimate_ironman", "hardcore_ironman", "group_ironman",
    "hardcore_group_ironman", "unranked_group_ironman",
}
IRON_LABELS = {
    "ironman": "Ironman", "ultimate_ironman": "Ultimate ironman",
    "hardcore_ironman": "Hardcore ironman", "group_ironman": "Group ironman",
    "hardcore_group_ironman": "Hardcore group ironman",
    "unranked_group_ironman": "Group ironman",
}

# Lists hold spares past what a page shows: a clan's designer can remove an
# entry and the next one takes its place (services/wrapped_design.py).
TOP_MEMBERS = 10
TOP_BIGGEST = 12
CLOG_FIRSTS_SHOWN = 12
AWARD_KEYS = ("clog_slots", "pets", "pbs", "cas", "slayer_tasks", "quests", "deaths", "pvp_kills")
# Below these a year award reads as a joke ("Most PvP kills: 1"), so it is left out.
AWARD_MIN = {"clog_slots": 10, "pets": 2, "pbs": 5, "cas": 10, "slayer_tasks": 10,
             "quests": 5, "deaths": 25, "pvp_kills": 10}


def _rows(session, sql: str, params: dict, expanding: Iterable[str] = ()) -> list:
    stmt = text(sql)
    for name in expanding:
        stmt = stmt.bindparams(bindparam(name, expanding=True))
    return session.execute(stmt, params).fetchall()


# --------------------------------------------------------------------------- #
# Rare items and the year's rare drops (cached per process for a batch run)
# --------------------------------------------------------------------------- #
_rare_cache: dict = {"at": 0.0, "odds": None, "mega": None}
_drops_cache: dict = {}


def rare_items(session) -> tuple[dict[int, Optional[int]], set[int]]:
    """``({item_id: one_in or None}, mega_ids)`` for every collection log item
    that is rare from every source. Mega-rares carry ``None`` odds: their
    table odds understate them, so no number is shown."""
    if _rare_cache["odds"] is not None and time.time() - _rare_cache["at"] < 3600:
        return _rare_cache["odds"], _rare_cache["mega"]
    clog = pw.notable_item_ids(session)
    worst: dict[int, float] = {}
    for item, npc, p in _rows(session,
            "SELECT item_id, npc_id, MIN(rarity * rolls) FROM xenforo.dt_npc_loot "
            "WHERE rarity > 0 GROUP BY item_id, npc_id", {}):
        p = float(p)
        if int(npc) in RAID_NPC_IDS:
            p /= RAID_PURPLE_DIVISOR
        worst[int(item)] = max(worst.get(int(item), 0.0), p)
    names = pw._item_names(session, clog)
    mega = {i for i in clog
            if names.get(i) in MEGA_RARE_NAMES
            or any((names.get(i) or "").startswith(pfx) for pfx in MEGA_RARE_PREFIXES)}
    odds: dict[int, Optional[int]] = {}
    for i in clog:
        if i in mega:
            odds[i] = None
        elif i in worst and 0 < worst[i] <= RARE_MAX_PROB:
            odds[i] = int(round(1 / worst[i]))
    _rare_cache.update(at=time.time(), odds=odds, mega=mega)
    return odds, mega


def year_rare_drops(session, year: int, through: Optional[date] = None) -> dict[int, list]:
    """``{player_id: [(drop_id, item_id, npc_id, date, value, image_url)]}``
    for the year's rare collection log drops. One scan on the item index,
    reused by every clan in the run."""
    key = (year, through)
    if key in _drops_cache:
        return _drops_cache[key]
    odds, _mega = rare_items(session)
    lo, hi = pw.year_bounds(year, through)
    out: dict[int, list] = defaultdict(list)
    if odds:
        for did, pid, item, npc, added, value, qty, img in _rows(session,
                "SELECT drop_id, player_id, item_id, npc_id, date_added, value, quantity, image_url "
                "FROM drops FORCE INDEX (ix_drops_item_id) "
                "WHERE item_id IN :items AND date_added >= :lo AND date_added < :hi AND hidden = 0",
                {"items": sorted(odds), "lo": lo, "hi": hi}, ("items",)):
            out[int(pid)].append((int(did), int(item), int(npc) if npc is not None else None,
                                  added, int(value or 0) * int(qty or 1), img))
    _drops_cache.clear()
    _drops_cache[key] = dict(out)
    return _drops_cache[key]


def moment_score(one_in: Optional[int], mega: bool, iron: bool, first: bool,
                 clan_first: bool, value: int) -> float:
    """Rarity first; the rest are tie-breakers that make a better story.

    Table odds count up to 1 in 10,000 (4.0) and the curated tier sits at
    6.0, so no bonus can lift a merely rare drop over a mega-rare: an
    ironman's gilded platebody is a great moment, a Twisted bow is a better
    one."""
    base = MEGA_BASE if mega else min(RARITY_CAP, math.log10(max(one_in or 500, 2)))
    return round(base + (IRON_BONUS if iron else 0) + (0.6 if first else 0)
                 + (0.4 if clan_first else 0) + math.log10(max(value, 1)) / 20, 3)


def _moments(session, roster: list[int], year: int, through: Optional[date],
             group_id: int, names: dict, account_types: dict,
             clan_firsts: dict) -> list[dict]:
    odds, mega = rare_items(session)
    drops = year_rare_drops(session, year, through)
    cands = []
    for pid in roster:
        for did, item, npc, added, value, img in drops.get(pid, ()):
            cands.append((pid, did, item, npc, added, value, img))
    if not cands:
        return []
    # A first-ever drop: no earlier copy of this item for this player.
    lo, _hi = pw.year_bounds(year, through)
    earlier = set()
    pairs = {(c[0], c[2]) for c in cands}
    for pid, item in _rows(session,
            "SELECT DISTINCT player_id, item_id FROM drops FORCE INDEX (ix_drops_item_id) "
            "WHERE item_id IN :items AND player_id IN :pids AND date_added < :lo",
            {"items": sorted({p[1] for p in pairs}), "pids": sorted({p[0] for p in pairs}),
             "lo": lo}, ("items", "pids")):
        earlier.add((int(pid), int(item)))
    # Two copies in the same year: only the first one is a first.
    first_seen: dict = {}
    for c in sorted(cands, key=lambda c: c[4]):
        first_seen.setdefault((c[0], c[2]), c[1])

    item_names = pw._item_names(session, {c[2] for c in cands})
    npc_names = pw._npc_names(session, {c[3] for c in cands if c[3] is not None})
    scored = []
    for pid, did, item, npc, added, value, img in cands:
        acct = account_types.get(pid)
        iron = acct in IRON_TYPES
        first = (pid, item) not in earlier and first_seen.get((pid, item)) == did
        cf = clan_firsts.get(item)
        clan_first = bool(cf and cf.get("player_id") == pid and cf.get("year") == year)
        score = moment_score(odds.get(item), item in mega, iron, first, clan_first, value)
        scored.append((score, {
            "drop_id": did, "player_id": pid, "player": names.get(pid),
            "item_id": item, "item": item_names.get(item),
            "npc_id": npc, "source": npc_names.get(npc) if npc is not None else None,
            "date": added.date().isoformat() if hasattr(added, "date") else str(added)[:10],
            "value": value, "one_in": odds.get(item), "mega": item in mega,
            "account_type": acct if iron else None,
            "account_label": IRON_LABELS.get(acct) if iron else None,
            "first": first, "clan_first": clan_first,
            "image_url": recap._public_image_url(img),
            "score": score,
        }))
    scored.sort(key=lambda s: -s[0])
    return with_spares([m for _s, m in scored], MOMENTS_KEPT)


def pick_moments(scored: list[dict], kept_n: int = MOMENTS_KEPT) -> list[dict]:
    """Best-first, one per item and per player, ironmen at most IRON_SHARE of
    the reel. ``scored`` is already sorted best first."""
    iron_cap = max(1, math.ceil(kept_n * IRON_SHARE))
    kept, per_player, seen_items, irons = [], defaultdict(int), defaultdict(int), 0
    for m in scored:
        if per_player[m["player_id"]] >= MOMENTS_PER_PLAYER or seen_items[m["item_id"]] >= MOMENTS_PER_ITEM:
            continue
        iron = bool(m.get("account_type"))
        if iron and irons >= iron_cap:
            continue
        per_player[m["player_id"]] += 1
        seen_items[m["item_id"]] += 1
        irons += iron
        kept.append(m)
        if len(kept) >= kept_n:
            break
    return kept


def with_spares(scored: list[dict], kept_n: int) -> list[dict]:
    """The usual pick, then a second pick from what's left as spares, so a
    clan that removes an entry gets the next one in line. Spares never repeat
    an item or a player already shown."""
    shown = pick_moments(scored, kept_n)
    used_items = {m["item_id"] for m in shown}
    used_players = {m["player_id"] for m in shown}
    rest = [m for m in scored if m not in shown
            and m["item_id"] not in used_items and m["player_id"] not in used_players]
    return shown + pick_moments(rest, kept_n)


# --------------------------------------------------------------------------- #
# The grind: log slots that took far longer than the drop rate says
# --------------------------------------------------------------------------- #
GRIND_MIN_RATIO = 3.0       # kills over the drop rate's expectation
GRIND_MIN_ONE_IN = 100      # common-ish drops make noisy "45x" stories
GRIND_KEPT = 5
GRIND_LOOKUPS = 2500      # kill-count lookups per clan (index seeks), rarest first


def grind_score(ratio: float, iron: bool) -> float:
    """How dry, on a log scale: 3x is notable, 10x is legendary."""
    return round(math.log2(max(ratio, 1.0)) + (IRON_BONUS if iron else 0), 3)


def _npc_item_odds(session, pairs: set) -> dict:
    """``{(npc_id, item_id): one_in}`` from the drop tables, outside raids
    (a raid's per-run odds depend on points and invocations)."""
    if not pairs:
        return {}
    npcs = sorted({n for n, _i in pairs if n not in RAID_NPC_IDS})
    items = sorted({i for _n, i in pairs})
    if not npcs or not items:
        return {}
    out = {}
    for npc, item, p in _rows(session,
            "SELECT npc_id, item_id, MAX(rarity * rolls) FROM xenforo.dt_npc_loot "
            "WHERE npc_id IN :n AND item_id IN :i AND rarity > 0 GROUP BY npc_id, item_id",
            {"n": npcs, "i": items}, ("n", "i")):
        if p and float(p) > 0:
            out[(int(npc), int(item))] = int(round(1 / float(p)))
    return out


def _grind(session, roster: list[int], year: int, through: Optional[date],
           names: dict, account_types: dict) -> list[dict]:
    """New collection log slots this year that came at a kill count well past
    the drop rate: "got it at 2,300 kc, 4.6x the rate". The slot is new, so
    the kill count at the drop is the whole grind for it."""
    lo, hi = pw.year_bounds(year, through)
    rows = _rows(session,
        "SELECT player_id, item_id, npc_id, date_added FROM collection "
        "WHERE player_id IN :ids AND date_added >= :lo AND date_added < :hi "
        "  AND npc_id IS NOT NULL",
        {"ids": roster, "lo": lo, "hi": hi}, ("ids",))
    odds = _npc_item_odds(session, {(int(n), int(i)) for _p, i, n, _d in rows})
    # Only rare slots can be a grind story; look their kill counts up one by
    # one on the (player_id, date_added) index, rarest first and capped.
    # A correlated subquery over every slot ran past two minutes on drops.
    rare = sorted(((int(p), int(i), int(n), d, odds[(int(n), int(i))]) for p, i, n, d in rows
                   if odds.get((int(n), int(i)), 0) >= GRIND_MIN_ONE_IN),
                  key=lambda r: -r[4])[:GRIND_LOOKUPS]
    slots = []
    for pid, item, npc, added, _one_in in rare:
        kc = _rows(session,
            "SELECT kill_count FROM drops FORCE INDEX (ix_drops_player_id_date_added) "
            "WHERE player_id = :p AND date_added BETWEEN :a - INTERVAL 10 MINUTE "
            "  AND :a + INTERVAL 10 MINUTE AND item_id = :i AND kill_count IS NOT NULL "
            "ORDER BY date_added LIMIT 1", {"p": pid, "a": added, "i": item})
        if kc and kc[0][0]:
            slots.append((pid, item, npc, added, int(kc[0][0])))
    cands = []
    for pid, item, npc, added, kc in slots:
        one_in = odds.get((npc, item))
        if not one_in or one_in < GRIND_MIN_ONE_IN:
            continue
        ratio = kc / one_in
        if ratio < GRIND_MIN_RATIO:
            continue
        iron = account_types.get(pid) in IRON_TYPES
        cands.append({"player_id": pid, "item_id": item, "npc_id": npc, "kc": kc,
                      "one_in": one_in, "ratio": round(ratio, 1),
                      "date": added.date().isoformat() if hasattr(added, "date") else str(added)[:10],
                      "account_type": account_types.get(pid) if iron else None,
                      "account_label": IRON_LABELS.get(account_types.get(pid)) if iron else None,
                      "score": grind_score(ratio, iron)})
    cands.sort(key=lambda c: -c["score"])
    kept = with_spares(cands, GRIND_KEPT)
    item_names = pw._item_names(session, {c["item_id"] for c in kept})
    npc_names = pw._npc_names(session, {c["npc_id"] for c in kept})
    for c in kept:
        c["player"] = names.get(c["player_id"])
        c["item"] = item_names.get(c["item_id"])
        c["source"] = npc_names.get(c["npc_id"])
    return kept


# --------------------------------------------------------------------------- #
# Deaths (tracked since 2026-07)
# --------------------------------------------------------------------------- #
DEATHS_SINCE = "2026-07"
DEATH_ROWS = 4


def _deaths(session, roster: list[int], year: int, through: Optional[date],
            names: dict) -> dict:
    lo, hi = pw.year_bounds(year, through)
    p = {"ids": roster, "lo": lo, "hi": hi}
    base = "FROM player_deaths WHERE player_id IN :ids AND date_added >= :lo AND date_added < :hi"
    total = _rows(session, f"SELECT COUNT(*), SUM(is_pvp), SUM(is_safe_death), "
                           f"COUNT(DISTINCT player_id) {base}", p, ("ids",))[0]
    if not total[0]:
        return {}
    plankers = _rows(session, f"SELECT player_id, COUNT(*) c {base} GROUP BY player_id "
                              f"ORDER BY c DESC LIMIT 3", p, ("ids",))
    places = _rows(session, f"SELECT region_name, COUNT(*) c {base} AND region_name IS NOT NULL "
                            f"AND region_name <> '' GROUP BY region_name ORDER BY c DESC LIMIT :n",
                   {**p, "n": DEATH_ROWS}, ("ids",))
    # Only killers we know as NPCs: a player's name in the source column would
    # put someone who isn't in the clan on its card.
    foes = _rows(session, f"SELECT d.source, COUNT(*) c {base.replace('FROM player_deaths', 'FROM player_deaths d')} "
                          f"AND d.source IS NOT NULL AND d.is_pvp = 0 "
                          f"AND EXISTS (SELECT 1 FROM npc_list n WHERE n.npc_name = d.source) "
                          f"GROUP BY d.source ORDER BY c DESC LIMIT :n",
                 {**p, "n": DEATH_ROWS}, ("ids",))
    top_place = _rows(session, f"SELECT region_name, COUNT(*) c {base} AND player_id = :pid "
                               f"AND region_name IS NOT NULL AND region_name <> '' "
                               f"GROUP BY region_name ORDER BY c DESC LIMIT 1",
                      {**p, "pid": int(plankers[0][0])}, ("ids",)) if plankers else []
    out = {
        "total": int(total[0]), "pvp": int(total[1] or 0), "safe": int(total[2] or 0),
        "members": int(total[3] or 0),
        "since": DEATHS_SINCE if year == 2026 else None,
        "planker": {"name": names.get(int(plankers[0][0])), "deaths": int(plankers[0][1]),
                    "favourite": top_place[0][0] if top_place else None} if plankers else None,
        "runners_up": [{"name": names.get(int(pid)), "deaths": int(c)} for pid, c in plankers[1:]],
        "places": [{"name": n, "deaths": int(c)} for n, c in places],
        "foes": [{"name": n, "deaths": int(c)} for n, c in foes],
    }
    return out


# --------------------------------------------------------------------------- #
# Pets: every distinct pet, with how many the clan got
# --------------------------------------------------------------------------- #
PET_KINDS_SHOWN = 60       # the page shows 16; the rest are swaps


def _pets(session, roster: list[int], year: int, through: Optional[date],
          names: dict) -> dict:
    lo, hi = pw.year_bounds(year, through)
    rows = _rows(session,
        "SELECT item_id, MAX(pet_name), COUNT(*), MIN(date_added), "
        "  SUBSTRING_INDEX(GROUP_CONCAT(player_id ORDER BY date_added), ',', 1) "
        "FROM player_pets WHERE player_id IN :ids AND date_added >= :lo AND date_added < :hi "
        "GROUP BY item_id", {"ids": roster, "lo": lo, "hi": hi}, ("ids",))
    if not rows:
        return {}
    kinds = [{"item_id": int(i), "pet": n, "count": int(c),
              "first": names.get(int(first)) if first else None,
              "date": d.date().isoformat() if hasattr(d, "date") else str(d)[:10]}
             for i, n, c, d, first in rows]
    # Most received first; a single copy of a pet still shows when there is room.
    kinds.sort(key=lambda k: (-k["count"], k["date"]))
    return {"total": sum(k["count"] for k in kinds), "kinds": len(kinds),
            "list": kinds[:PET_KINDS_SHOWN]}


# --------------------------------------------------------------------------- #
# Biggest drops, one row per item
# --------------------------------------------------------------------------- #
BIG_ITEM_MIN = 20_000_000   # average value per drop for an item to be a candidate
# Stackables that are never a "drop" story. Coins also has ~40M rows, so one
# thin month whose biggest drop was a coin stack sent the item-index read past
# the DB timeout for the largest clans (group 275, 2026-12-21).
NOT_BIG_DROP_ITEMS = frozenset({995, 13204})   # Coins, Platinum token


def _biggest_drops(session, roster: list[int], months: list, year: int,
                   through: Optional[date], names: dict) -> list[dict]:
    """The clan's most valuable single drops, best copy of each item, with
    how many the clan got. Candidates are the items worth BIG_ITEM_MIN or
    more per drop in any month's top items, plus each month's biggest."""
    items = set()
    for _p, snap in months:
        for it in snap.get("top_items") or []:
            drops = int(it.get("drops") or 0)
            if drops and int(it.get("loot") or 0) / drops >= BIG_ITEM_MIN and it.get("item_id"):
                items.add(int(it["item_id"]))
        bd = snap.get("biggest_drop") or {}
        # A quiet month's "biggest" can be a 1-coin stack: hold it to the same bar.
        if bd.get("item_id") and int(bd.get("value") or 0) >= BIG_ITEM_MIN:
            items.add(int(bd["item_id"]))
    items -= NOT_BIG_DROP_ITEMS
    if not items:
        return []
    lo, hi = pw.year_bounds(year, through)
    rows = _rows(session,
        "SELECT drop_id, player_id, item_id, npc_id, date_added, value * quantity, image_url "
        "FROM drops FORCE INDEX (ix_drops_item_id) WHERE item_id IN :items "
        "AND player_id IN :ids AND date_added >= :lo AND date_added < :hi AND hidden = 0",
        {"items": sorted(items), "ids": roster, "lo": lo, "hi": hi}, ("items", "ids"))
    by_item: dict = {}
    for did, pid, item, npc, added, value, img in sorted(rows, key=lambda r: -int(r[5] or 0)):
        item = int(item)
        if item in by_item:
            by_item[item]["count"] += 1
            continue
        by_item[item] = {"player_id": int(pid), "player": names.get(int(pid)), "item_id": item,
                         "npc_id": int(npc) if npc is not None else None, "value": int(value or 0),
                         "date": added.date().isoformat() if hasattr(added, "date") else str(added)[:10],
                         "image_url": recap._public_image_url(img), "count": 1}
    best = sorted(by_item.values(), key=lambda d: -d["value"])[:TOP_BIGGEST]
    item_names = pw._item_names(session, {d["item_id"] for d in best})
    npc_names = pw._npc_names(session, {d["npc_id"] for d in best if d["npc_id"] is not None})
    for d in best:
        d["item"] = item_names.get(d["item_id"])
        d["source"] = npc_names.get(d.pop("npc_id")) if d.get("npc_id") is not None else None
    return best


# --------------------------------------------------------------------------- #
# Other reads
# --------------------------------------------------------------------------- #
def _clan_log_firsts(session, group_id: int, year: int,
                     through: Optional[date]) -> tuple[dict, dict]:
    """``(summary, {item_id: first})``: slots the clan logged for the first
    time this year, rarest first, and the clan's first owner of every item."""
    last = f"{year}-{12 if through is None else through.month:02d}"
    rows = _rows(session,
        "SELECT f.item_id, f.month, f.player_id, f.obtained_at FROM clan_log_firsts f "
        "JOIN (SELECT item_id, MIN(month) AS m FROM clan_log_firsts "
        "      WHERE group_id = :g GROUP BY item_id) x "
        "  ON x.item_id = f.item_id AND x.m = f.month "
        "WHERE f.group_id = :g AND f.month <= :last", {"g": group_id, "last": last})
    from services.clan_log import optional_slot_ids

    optional = optional_slot_ids(session)
    firsts = {}
    for item, month, pid, at in rows:
        if int(item) in optional:
            continue
        firsts[int(item)] = {"player_id": int(pid), "year": int(str(month)[:4]), "at": at}
    this_year = {i: f for i, f in firsts.items() if f["year"] == year}
    if not this_year:
        return {}, firsts
    odds, mega = rare_items(session)
    ranked = sorted(this_year, key=lambda i: (
        0 if i in mega else 1, -(odds.get(i) or 0), i))
    shown = ranked[:CLOG_FIRSTS_SHOWN]
    names = recap._player_names(session, sorted({this_year[i]["player_id"] for i in shown}))
    item_names = pw._item_names(session, shown)
    summary = {
        "count": len(this_year),
        "total": len(firsts),
        "rarest": [{"item_id": i, "item": item_names.get(i),
                    "player": names.get(this_year[i]["player_id"]),
                    "one_in": odds.get(i), "mega": i in mega} for i in shown],
    }
    return summary, firsts


def _member_year_loot(roster: list[int], months: list[tuple[str, dict]]) -> dict[int, int]:
    """Exact year loot per member from the monthly Redis totals. A clan with
    an item floor ranks members on its floored monthly cards instead (Redis
    holds every-item totals), summed from each month's top members."""
    floored = any(snap.get("item_floor") for _p, snap in months)
    totals: dict[int, int] = defaultdict(int)
    if floored:
        for _p, snap in months:
            for m in snap.get("top_members") or []:
                totals[int(m["player_id"])] += int(m.get("loot") or 0)
        return dict(totals)
    for period, _snap in months:
        for pid, gp in recap._redis_totals(roster, recap.period_partition(period)).items():
            totals[int(pid)] += int(gp or 0)
    return dict(totals)


def _fold_awards(months: list[tuple[str, dict]], names: dict) -> list[dict]:
    """Year-long awards from the monthly standouts. Each month carries only its
    leaders, so a member's figure is a floor; the leader is right whenever
    they led the months that mattered, which is the usual shape."""
    labels: dict = {}
    sums: dict = defaultdict(lambda: defaultdict(int))
    for _p, snap in months:
        for cat in ((snap.get("standouts") or {}).get("categories") or []):
            key = cat.get("key")
            if key not in AWARD_KEYS:
                continue
            labels[key] = cat.get("label")
            for e in cat.get("entries") or []:
                sums[key][int(e["player_id"])] += int(e.get("value") or 0)
    out = []
    for key in AWARD_KEYS:
        if key not in sums:
            continue
        pid, value = max(sums[key].items(), key=lambda kv: kv[1])
        if value < AWARD_MIN.get(key, 1):
            continue
        out.append({"key": key, "label": labels.get(key), "player_id": pid,
                    "name": names.get(pid), "value": value})
    return out


def _agree_with_deaths_page(facts: dict) -> None:
    """The deaths page counts every death we tracked; awards and the
    achievements grid fold monthly leaders and counts, which undercount. When
    the deaths page has a planker, the other pages take its figures, so the
    story never names two different "most deaths"."""
    deaths = facts.get("deaths") or {}
    planker = deaths.get("planker") or {}
    if not planker.get("deaths"):
        return
    ach = facts.get("achievements")
    if isinstance(ach, dict) and deaths.get("total"):
        ach["deaths"] = int(deaths["total"])
    for a in facts.get("awards") or []:
        if a.get("key") == "deaths":
            a["name"] = planker.get("name")
            a["value"] = int(planker["deaths"])
            a.pop("player_id", None)


def _month_cards(session, group_id: int, year: int, through: Optional[date],
                 persist: bool, skipped: Optional[list] = None) -> list[tuple[str, dict]]:
    last_month = 12 if through is None else through.month
    months = []
    for m in range(1, last_month + 1):
        period = f"{year}-{m:02d}"
        stored = recap.load_snapshot(session, recap.SCOPE_GROUP, group_id, period)
        if stored:
            months.append((period, stored))
            continue
        try:
            payload = recap.compute_group_month(session, group_id, period)
        except recap.RosterTooLarge:
            raise
        except Exception as exc:
            # One month too heavy to compute (a big clan with an item floor
            # can outrun the read timeout) must not sink the whole year: the
            # story goes ahead without it and says which months it lacks.
            session.rollback()
            log.warning("group wrapped %s: month %s skipped: %r", group_id, period, exc)
            if skipped is not None:
                skipped.append(period)
            continue
        if not payload:
            continue
        if persist and recap.period_closed(period):
            recap.save_snapshot(session, recap.SCOPE_GROUP, group_id, period, payload)
            session.commit()
        months.append((period, payload))
    return months


# --------------------------------------------------------------------------- #
# Persona and slides
# --------------------------------------------------------------------------- #
def _persona_candidates(f: dict) -> list:
    out = []
    loot = f.get("loot") or {}
    clan = f.get("clan") or {}
    active = max(1, clan.get("members_active") or 1)
    ach = f.get("achievements") or {}
    events = f.get("events") or []
    habits = f.get("habits") or {}
    raid_share = loot.get("raid_share") or 0
    if raid_share:
        out.append((raid_share / 0.4, "raid_clan", "The Raid Clan",
                    "Purple is the clan colour.",
                    [f"{round(raid_share * 100)}% of the clan's loot came from raids"]))
    if events:
        hosted = sum(1 for e in events if e.get("hosted"))
        out.append((len(events) / 4, "event_clan", "The Event Clan",
                    "There was always something on.",
                    [f"{len(events)} events played" + (f", {hosted} hosted" if hosted else "")]))
    pets = (f.get("pets") or {}).get("total") or ach.get("pets") or 0
    if pets:
        out.append((pets / active / 0.5, "pet_sanctuary", "The Pet Sanctuary",
                    "The clan hall is mostly followers now.",
                    [f"{pets:,} pets between {active} members"]))
    clog = (f.get("clan_log") or {}).get("count") or 0
    if clog:
        out.append((clog / 60, "collectors", "The Collectors",
                    "Every new slot got a cheer.",
                    [f"{clog} collection log slots new to the clan"]))
    sk = f.get("skills") or {}
    if sk.get("xp") and sk.get("measured"):
        per = sk["xp"] / sk["measured"]
        out.append((per / 25_000_000, "skillers", "The Skillers",
                    "Bossing is fine, but have you seen the XP drops?",
                    [f"{round(sk['xp'] / 1e9, 2)}B XP gained between {sk['measured']} members"]))
    deaths = f.get("deaths") or {}
    if deaths.get("total"):
        out.append((deaths["total"] / active / 40, "daredevils", "The Daredevils",
                    "Death is just a fast way back to the bank.",
                    [f"{deaths['total']:,} deaths since {deaths.get('since') or 'the summer'}"]))
    ehb = loot.get("ehb") or 0
    if ehb:
        out.append((ehb / active / 150, "grinders", "The Grinders",
                    "Efficient, relentless, slightly worrying.",
                    [f"{round(ehb):,} efficient hours bossed"]))
    night = habits.get("night_share") or 0
    if night:
        out.append((night / 0.3, "night_shift", "The Night Shift",
                    "The clan chat never went quiet.",
                    [f"{round(night * 100)}% of active hours after midnight (UTC)"]))
    return out


def pick_persona(facts: dict) -> dict:
    cands = [c for c in _persona_candidates(facts) if c[0] >= 1.0]
    if not cands:
        return {"key": "fellowship", "title": "The Fellowship",
                "blurb": "A bit of everything, done together.", "reasons": [], "strength": 0}
    strength, key, title, blurb, reasons = max(cands, key=lambda c: c[0])
    return {"key": key, "title": title, "blurb": blurb, "reasons": reasons,
            "strength": round(strength, 2)}


# (kind, weight). None = always shown. Event slides expand to one per event.
SLIDE_ORDER = (
    ("intro", None),
    ("total_loot", None),
    ("monthly", 40),
    ("mvps", 80),
    ("biggest_drops", 75),
    ("moments", 95),
    ("grind", 88),
    ("top_bosses", 55),
    ("clan_log", 70),
    ("pets", 72),
    ("skills", 78),
    ("skill_leaders", 74),
    ("nines", 80),
    ("achievements", 50),
    ("awards", 60),
    ("deaths", 68),
    ("events", 65),
    ("event", 62),
    ("habits", 35),
    ("persona", None),
    ("summary", None),
)
EVENT_SLIDES_MAX = 3
EVENT_SLIDES_AVAILABLE = 8     # a clan's designer may add more event pages


def _present(facts: dict, events_max: int) -> list[tuple]:
    present = []
    for kind, weight in SLIDE_ORDER:
        if kind == "event":
            for i, ev in enumerate((facts.get("events") or [])[:events_max]):
                # Each event slide scores lower than the last; the busiest leads.
                present.append(("event", weight, weight - i * 4 + min(8, ev.get("participants", 0) / 5), i))
            continue
        score = _slide_score(kind, weight, facts)
        if score is not None:
            present.append((kind, weight, score, None))
    return present


def available_slides(facts: dict) -> list[dict]:
    """Every page this clan has data for, in default order: what the
    designer offers (build_slides picks the default story from these)."""
    out = []
    for kind, _w, _score, index in _present(facts, EVENT_SLIDES_AVAILABLE):
        out.append({"kind": kind, **({"index": index} if index is not None else {})})
    return out


def build_slides(facts: dict) -> list[dict]:
    present = _present(facts, EVENT_SLIDES_MAX)
    mandatory = [p for p in present if p[1] is None]
    optional = sorted((p for p in present if p[1] is not None), key=lambda p: -p[2])
    keep = {id(p) for p in mandatory} | {id(p) for p in optional[: max(0, MAX_SLIDES - len(mandatory))]}
    out = []
    for p in present:
        if id(p) in keep:
            slide = {"kind": p[0], "score": round(p[2], 1)}
            if p[3] is not None:
                slide["index"] = p[3]
            out.append(slide)
    return out


def _slide_score(kind: str, weight: Optional[int], f: dict) -> Optional[float]:
    if weight is None:
        return 1000.0
    loot = f.get("loot") or {}
    if kind == "monthly":
        return weight if len(loot.get("by_month") or []) >= 3 else None
    if kind == "mvps":
        return weight if len(f.get("members") or []) >= 2 else None
    if kind == "biggest_drops":
        return weight if loot.get("biggest_drops") else None
    if kind == "moments":
        ms = f.get("moments") or []
        return weight + sum(1 for m in ms if m.get("mega")) * 2 if ms else None
    if kind == "top_bosses":
        return weight if loot.get("top_npcs") else None
    if kind == "clan_log":
        return weight if (f.get("clan_log") or {}).get("count") else None
    if kind == "pets":
        pets = f.get("pets") or {}
        return weight + min(10, pets.get("kinds", 0) / 2) if pets.get("total") else None
    if kind == "grind":
        g = f.get("grind") or []
        return weight + min(6, max(x["ratio"] for x in g)) if g else None
    if kind == "deaths":
        return weight if (f.get("deaths") or {}).get("planker") else None
    sk = f.get("skills") or {}
    if kind == "skills":
        return weight if sk.get("xp") and sk.get("skills") else None
    if kind == "skill_leaders":
        return weight if len(sk.get("top_xp") or []) >= 3 else None
    if kind == "nines":
        n = (sk.get("new_99s") or {}).get("count") or 0
        return weight + min(10, len(sk.get("maxed") or []) * 3) if n else None
    if kind == "achievements":
        ach = f.get("achievements") or {}
        return weight if sum(int(ach.get(k) or 0) for k in ("pbs", "cas", "clog_slots", "quests")) else None
    if kind == "awards":
        return weight if len(f.get("awards") or []) >= 2 else None
    if kind == "events":
        return weight if len(f.get("events") or []) >= 2 else None
    if kind == "habits":
        return weight if (f.get("habits") or {}).get("prime_hour") is not None else None
    return None


# --------------------------------------------------------------------------- #
# Compose
# --------------------------------------------------------------------------- #
def compute_group_wrapped(session, group_id: int, year: int, *,
                          through: Optional[date] = None,
                          persist_months: bool = True) -> Optional[dict]:
    """The Wrapped payload for one clan, or ``None`` for a quiet year (or a
    synthetic group too large to be a clan: ``recap.RosterTooLarge``)."""
    roster = recap._visible_group_player_ids(session, group_id)
    if not roster:
        return None
    if len(roster) > recap.MAX_ROSTER_FOR_RECAP:
        raise recap.RosterTooLarge(f"group {group_id} has {len(roster)} members")
    skipped: list[str] = []
    months = _month_cards(session, group_id, year, through, persist_months, skipped)
    folded = recap.fold_months(recap.SCOPE_GROUP, months, str(year))
    if not folded or int(folded["totals"].get("drops") or 0) < MIN_GROUP_DROPS:
        return None

    member_loot = _member_year_loot(roster, months)
    active = [pid for pid, gp in member_loot.items() if gp > 0]
    if len(active) < MIN_ACTIVE_MEMBERS:
        return None
    names = recap._player_names(session, roster)
    group_row = session.execute(text(
        "SELECT group_name, icon_url FROM `groups` WHERE group_id = :g"), {"g": group_id}).first()

    total_loot = sum(member_loot.values())
    ranked = sorted(active, key=lambda p: -member_loot[p])
    members = [{"player_id": pid, "name": names.get(pid), "loot": member_loot[pid],
                "share": round(member_loot[pid] / total_loot, 3) if total_loot else 0}
               for pid in ranked[:TOP_MEMBERS]]

    biggest_drops = _biggest_drops(session, roster, months, year, through, names)

    top_npcs = folded.get("top_npcs") or []
    raid_loot = sum(n["loot"] for n in top_npcs
                    if any(m in (n.get("name") or "").lower() for m in pw.RAID_NAME_MARKERS))
    folded_loot = int(folded["totals"].get("loot") or 0) or total_loot

    try:
        from web_api.common import player_account_types
        account_types = player_account_types()
    except Exception:
        account_types = {}
    clan_log, firsts = _clan_log_firsts(session, group_id, year, through)
    moments = _moments(session, roster, year, through, group_id, names, account_types, firsts)
    iron_members = sum(1 for p in active if account_types.get(p) in IRON_TYPES)

    pets = _pets(session, roster, year, through, names)
    grind = _grind(session, roster, year, through, names, account_types)
    deaths = _deaths(session, roster, year, through, names)
    from services import wrapped_skills
    skills = wrapped_skills.clan_skills(session, roster, year, through, names,
                                        hiscores=load_hiscores(session, group_id, year))

    habits: dict = {}
    by_hour = folded["activity"]["by_hour"]
    if sum(by_hour):
        habits["prime_hour"] = max(range(24), key=lambda h: by_hour[h])
        habits["night_share"] = round(sum(by_hour[h] for h in range(0, 5)) / sum(by_hour), 3)
        habits["by_hour"] = by_hour
        habits["timezone"] = "UTC"
    wk = folded["activity"].get("by_weekday") or []
    if sum(wk):
        habits["top_weekday"] = pw.WEEKDAY_NAMES[max(range(7), key=lambda d: wk[d])]

    from services import wrapped_events
    lo, hi = pw.year_bounds(year, through)

    def names_for(ids):
        # Guests and leavers are not on the roster; look those up.
        missing = sorted(i for i in ids if i not in names)
        extra = recap._player_names(session, missing) if missing else {}
        return {i: names.get(i, extra.get(i)) for i in ids}

    events = wrapped_events.group_events(session, group_id, lo, hi, names_for=names_for)

    totals = folded["totals"]
    facts = {
        "clan": {
            "id": group_id,
            "name": group_row[0] if group_row else None,
            "icon_url": group_row[1] if group_row else None,
            "members_total": len(roster),
            "members_active": len(active),
            "iron_members": iron_members,
        },
        "loot": {
            "total": folded_loot,
            "drops": int(totals.get("drops") or 0),
            "by_month": folded.get("by_month") or [],
            "peak_month": folded.get("peak_month"),
            "biggest_drops": biggest_drops,
            "top_items": (folded.get("top_items") or [])[:6],
            "top_npcs": top_npcs[:6] if folded.get("npc_months_covered") else [],
            "raid_share": round(raid_loot / folded_loot, 3) if folded_loot else 0,
            "ehb": totals.get("ehb"),
            "item_floor": folded.get("item_floor"),
            "item_floor_mixed": folded.get("item_floor_mixed", False),
            "months_missing": skipped,
        },
        "members": members,
        "moments": moments,
        "clan_log": clan_log,
        "pets": pets,
        "grind": grind,
        "deaths": deaths,
        "skills": skills,
        "achievements": folded.get("achievements") or {},
        "awards": _fold_awards(months, names),
        "events": events,
        "habits": habits,
        "rank": None,
    }
    _agree_with_deaths_page(facts)
    facts["persona"] = pick_persona(facts)
    return {
        "scope": SCOPE_GROUP_WRAPPED,
        "version": GROUP_WRAPPED_VERSION,
        "year": year,
        "through": (through or date(year, 12, 31)).isoformat(),
        "complete": through is None or through >= date(year, 12, 31),
        "subject": {"id": group_id, "name": facts["clan"]["name"]},
        "facts": facts,
        "slides": build_slides(facts),
        "available": available_slides(facts),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


PERSONA_MIN_PERCENTILE = 0.6   # a clan must stand out from most clans in its trait
PERSONA_MIN_CLANS = 10         # fewer stories than this: keep each clan's own pick


def apply_ranks(payloads: dict[int, dict]) -> None:
    """Rank every clan story against the others by year loot, in place, and
    pick each clan's persona against the other clans. The global story
    (services/wrapped_global.py) is not a clan and is left out."""
    payloads = {g: p for g, p in payloads.items() if not (p.get("facts") or {}).get("global")}
    order = sorted(payloads, key=lambda g: -int(payloads[g]["facts"]["loot"]["total"] or 0))
    n = len(order)
    for pos, gid in enumerate(order, 1):
        payloads[gid]["facts"]["rank"] = {
            "position": pos, "of": n,
            "top_percent": max(0.1, round(pos / n * 100, 1)) if n else None,
        }
    apply_personas(payloads)


def apply_personas(payloads: dict[int, dict]) -> None:
    """Each clan's persona is the trait where it is furthest ahead of the
    other clans (its percentile), not the one whose fixed scale runs largest:
    on fixed scales nearly every clan was "The Collectors", because any busy
    clan logs a few hundred new slots in a year."""
    if len(payloads) < PERSONA_MIN_CLANS:
        return
    cands = {gid: {c[1]: c for c in _persona_candidates(p["facts"])}
             for gid, p in payloads.items()}
    by_key: dict = defaultdict(list)
    for gid, cs in cands.items():
        for key, c in cs.items():
            by_key[key].append(c[0])
    n = len(payloads)
    for gid, cs in cands.items():
        best = None
        for key, c in cs.items():
            if c[0] < 1.0:      # still has to be notable on its own scale
                continue
            below = sum(1 for v in by_key[key] if v < c[0])
            pct = below / max(1, n - 1)   # clans without the trait count as below
            pct += (n - len(by_key[key])) / max(1, n - 1)
            pct = min(1.0, pct)
            if best is None or (pct, c[0]) > (best[0], best[1][0]):
                best = (pct, c)
        facts = payloads[gid]["facts"]
        if best is None or best[0] < PERSONA_MIN_PERCENTILE:
            facts["persona"] = {"key": "fellowship", "title": "The Fellowship",
                                "blurb": "A bit of everything, done together.",
                                "reasons": [], "strength": 0}
            continue
        pct, (strength, key, title, blurb, reasons) = best
        facts["persona"] = {"key": key, "title": title, "blurb": blurb, "reasons": reasons,
                            "strength": round(strength, 2), "percentile": round(pct, 2)}


SCOPE_HISCORES = "wom_hiscores"


def load_hiscores(session, group_id: int, year: int) -> dict:
    """Members' levels as WOM had them when the backfill ran
    (scripts/backfill_wom_year.py): ``{player_id: {"skills": {metric: [xp, level]}}}``.
    Never fetched here: building a story makes no WOM call."""
    snap = recap.load_snapshot(session, SCOPE_HISCORES, group_id, str(year)) or {}
    return {int(k): v for k, v in (snap.get("players") or {}).items()}


def save_group_wrapped(session, group_id: int, year: int, payload: dict):
    return recap.save_snapshot(session, SCOPE_GROUP_WRAPPED, group_id, str(year), payload)


def load_group_wrapped(session, group_id: int, year: int) -> Optional[dict]:
    return recap.load_snapshot(session, SCOPE_GROUP_WRAPPED, group_id, str(year))


def groups_with_months(session, year: int) -> list[int]:
    """Clans with at least one stored monthly recap this year: the batch's
    candidate list (a clan with no monthly card had no story)."""
    return [int(r[0]) for r in _rows(session,
        "SELECT DISTINCT subject_id FROM recap_snapshots "
        "WHERE scope = :sc AND period LIKE :y", {"sc": recap.SCOPE_GROUP, "y": f"{year}-%"})]
