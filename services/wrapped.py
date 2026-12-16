"""DropTracker Wrapped: the year-end story for one player.

Builds one payload per (player, year) and stores it in ``recap_snapshots``
under scope ``wrapped``. Every output reads that payload and nothing else: the
web story, the still share cards, the animated GIF and the rendered video. That
is the same rule the monthly recaps follow ("the snapshot is the artifact"),
and it is what keeps four formats from ever telling a player four different
things.

The payload has two halves:

* **facts**: the numbers, grouped by topic (``loot``, ``luck``, ``habits``,
  ``milestones``, ...). Everything a slide could want.
* **slides**: the ordered story picked from those facts for *this* player.
  Renderers walk the list and draw each ``kind``; they never decide what is
  interesting. Choosing is done here, once, so the GIF and the video agree with
  the web story about which moments mattered.

Load-bearing measurements (prod, 2026-12-16):

* A year-wide GROUP BY over every player on ``player_item_hourly_totals`` runs
  past the client timeout. Everything here is **per player**, on the
  ``player_id`` indexes, and the annual rank comes from Redis (a union of the
  twelve monthly boards), never from SQL.
* Per player-year: daily series 0.2-0.5 s, kills per NPC 0.8-2.7 s (the drops
  read, pinned to ``ix_drops_player_id_date_added``), rare drops 0.1-0.3 s.
* Monthly cards cost 0.02-1.3 s each. Closed months are loaded, or computed and
  persisted exactly as a recap page view would; a still-open month is computed
  live and never persisted (the recap rule: an open month's card is the one
  mistake that can't be walked back).

**Omit, never zero.** Several sources only begin partway through 2026 (deaths in
August, slayer in September, PvP in October). A fact that is empty is left out
and its slide is not offered; a fact that only covers part of the year carries
``since`` so the slide can say "since August" rather than imply a full year.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import bindparam, text

from services import recap

SCOPE_WRAPPED = "wrapped"
WRAPPED_VERSION = 1

# Players below this many drops across the year get no Wrapped. Low enough
# that a casual player still gets one, high enough that the story has
# something to say.
MIN_DROPS_FOR_WRAPPED = 50

# Kills at an NPC before its drop table is used for the luck maths. Below this
# the expectation is too small for "dry" or "spooned" to mean anything.
LUCK_MIN_KILLS = 20

# A drop-table line rarer than this (per kill) is a candidate for luck. The
# collection log catalog then narrows it to items people actually chase, so
# herbs and runes with a 1/128 line never decide whether a player was lucky.
LUCK_MAX_RATE = 1 / 50

# A dry streak needs at least this many expected drops before it is a story.
# Below 1, getting nothing is simply the likely outcome.
DRY_MIN_EXPECTED = 1.0

# Crowd calibration (see `excluded_pairs`): a line is treated as untracked when
# everyone together expected at least this many and received under this share.
CALIBRATION_MIN_EXPECTED = 8.0
CALIBRATION_MIN_RATIO = 0.3
# Below this many rated players a population percentile is noise; the
# theoretical one is used instead.
CALIBRATION_MIN_PLAYERS = 200

# Sources whose drop "rate" is not per kill in any sense a player would
# recognise: raid chests scale with points and invocation, clue caskets and
# minigame reward crates are rolled per reward, not per kill. Matched on the
# NPC name, lowercase, as a substring.
LUCK_EXCLUDED_NPC_NAMES = (
    "chambers of xeric", "theatre of blood", "tombs of amascut",
    "fractured archive", "clue", "casket", "reward", "wintertodt",
    "tempoross", "gauntlet", "barbarian assault", "pest control",
    "hallowed sepulchre", "lunar chest", "fortis colosseum",
    # Team bosses: the wiki rate is per kill for the whole team, and each
    # player's share depends on team size and contribution.
    "nex", "the nightmare", "yama", "royal titans", "branda", "eldric",
    "corporeal beast", "the hueycoatl", "scurrius",
)

# When each source started being tracked. Used for the ``since`` label only;
# a source whose first row lands after January says "since <month>".
SOURCE_STARTS = {
    "deaths": "2026-08",
    "slayer": "2026-09",
    "pvp": "2026-10",
}

# How many slides a story carries. Spotify-style stories run 10-15 cards; past
# that people stop tapping.
MAX_SLIDES = 14

MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)
WEEKDAY_NAMES = (
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
)


# --------------------------------------------------------------------------- #
# Pure helpers (unit-tested without a database)
# --------------------------------------------------------------------------- #
def year_bounds(year: int, through: Optional[date] = None) -> tuple[str, str]:
    """``[start, end)`` datetimes as strings. ``through`` (inclusive) cuts a
    year that has not finished yet at that day."""
    start = f"{year}-01-01 00:00:00"
    end_day = date(year + 1, 1, 1)
    if through is not None and through < end_day:
        end_day = through + timedelta(days=1)
    return start, end_day.strftime("%Y-%m-%d 00:00:00")


def hour_bounds(year: int, through: Optional[date] = None) -> tuple[str, str]:
    """The same window in the rollups' ``YYYY-MM-DD-HH`` form (inclusive)."""
    last = date(year, 12, 31)
    if through is not None and through < last:
        last = through
    return f"{year}-01-01-00", last.strftime("%Y-%m-%d") + "-23"


def daily_stats(rows: Iterable[tuple]) -> Optional[dict]:
    """Habits from one player's per-day series.

    ``rows`` is ``[(YYYY-MM-DD, loot, drops), ...]`` in any order. Returns days
    active, the longest run of consecutive active days, the best single day and
    the first and last day looted, or ``None`` for an empty series.
    """
    days: dict[date, tuple[int, int]] = {}
    for raw_day, loot, drops in rows:
        try:
            d = raw_day if isinstance(raw_day, date) else date.fromisoformat(str(raw_day))
        except ValueError:
            continue
        prev = days.get(d, (0, 0))
        days[d] = (prev[0] + int(loot or 0), prev[1] + int(drops or 0))
    if not days:
        return None
    ordered = sorted(days)
    best_run = run = 1
    best_start = run_start = ordered[0]
    best_end = ordered[0]
    for prev, cur in zip(ordered, ordered[1:]):
        if cur - prev == timedelta(days=1):
            run += 1
        else:
            run, run_start = 1, cur
        if run > best_run:
            best_run, best_start, best_end = run, run_start, cur
    best_day = max(ordered, key=lambda d: (days[d][0], days[d][1]))
    weekday_counts = [0] * 7
    for d in ordered:
        weekday_counts[d.weekday()] += 1
    weekend = weekday_counts[5] + weekday_counts[6]
    return {
        "days_active": len(ordered),
        "longest_streak": {
            "days": best_run,
            "start": best_start.isoformat(),
            "end": best_end.isoformat(),
        },
        "best_day": {
            "date": best_day.isoformat(),
            "loot": days[best_day][0],
            "drops": days[best_day][1],
        },
        "first_day": ordered[0].isoformat(),
        "last_day": ordered[-1].isoformat(),
        "weekday_days": weekday_counts,
        "weekend_share": round(weekend / len(ordered), 3),
    }


def poisson_cdf(k: int, lam: float) -> float:
    """P(X <= k) for X ~ Poisson(lam). Exact sum; k here is a drop count, so
    it stays small."""
    if lam <= 0:
        return 1.0
    if k < 0:
        return 0.0
    term = math.exp(-lam)
    total = term
    for i in range(1, k + 1):
        term *= lam / i
        total += term
    return min(1.0, total)


def normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def one_in(prob: float) -> Optional[int]:
    """``0.0123`` -> ``81``: "1 in 81 players". ``None`` when it would be
    meaningless (certain, or rounding to 1)."""
    if prob <= 0 or prob >= 0.5:
        return None
    return int(round(1.0 / prob))


def luck_lines(
    kills: dict[int, int],
    rates: Iterable[tuple],
    observed: dict[tuple[int, int], int],
    notable: set[int],
    item_names: dict[int, str],
    npc_names: dict[int, str],
) -> list[dict]:
    """One line per (NPC, item) this player was chasing: kills, the per-kill
    rate, expected and received.

    * ``kills``: tracked kills per NPC.
    * ``rates``: ``(npc_id, item_id, quantity, per_kill_probability)`` rows
      (``quantity`` may be omitted).
    * ``observed``: drops received, keyed ``(npc_id, item_id)``.
    * ``notable``: item ids worth a story (the collection log catalog).

    The raw lines are kept in the stored payload so a later pass can
    recalibrate them against the whole population (:func:`score_luck`).
    """
    # One line per (npc, item, quantity): the wiki lists an NPC's variants
    # under one id (Duke Sucellus and its awakened form share 12191, with the
    # awakened rates 3x better), so the rarest line is the one that applies to
    # an ordinary kill. Lines with different quantities are separate outcomes
    # and add.
    per_line: dict[tuple, float] = {}
    for row in rates:
        npc_id, item_id, prob = row[0], row[1], row[-1]
        quantity = row[2] if len(row) > 3 else None
        try:
            npc_id, item_id, prob = int(npc_id), int(item_id), float(prob)
        except (TypeError, ValueError):
            continue
        if item_id not in notable or prob <= 0 or prob > LUCK_MAX_RATE:
            continue
        if kills.get(npc_id, 0) < LUCK_MIN_KILLS:
            continue
        key = (npc_id, item_id, quantity)
        per_line[key] = min(prob, per_line.get(key, prob))
    per_pair: dict[tuple[int, int], float] = {}
    for (npc_id, item_id, _q), prob in per_line.items():
        per_pair[(npc_id, item_id)] = per_pair.get((npc_id, item_id), 0.0) + prob

    lines = []
    for (npc_id, item_id), prob in sorted(per_pair.items()):
        k = kills[npc_id]
        lines.append({
            "npc_id": npc_id,
            "npc_name": npc_names.get(npc_id) or f"NPC {npc_id}",
            "item_id": item_id,
            "item_name": item_names.get(item_id) or f"Item {item_id}",
            "kills": k,
            "rate": round(1.0 / prob) if prob else None,
            "expected": round(k * prob, 4),
            "received": int(observed.get((npc_id, item_id), 0)),
        })
    return lines


def pair_key(npc_id: int, item_id: int) -> str:
    return f"{int(npc_id)}:{int(item_id)}"


def excluded_pairs(calibration: Optional[dict]) -> set[str]:
    """(NPC, item) lines the whole population effectively never receives.

    Measured on prod: Vorkath's head (1/50) showed 39 expected and 0 received
    across 40 players. A line like that is not bad luck, it is a drop we do not
    record under that NPC, and scoring it would call everyone who killed
    Vorkath unlucky. With enough crowd evidence the line is dropped.
    """
    out = set()
    for key, (exp, rec) in ((calibration or {}).get("pairs") or {}).items():
        if exp >= CALIBRATION_MIN_EXPECTED and rec < exp * CALIBRATION_MIN_RATIO:
            out.add(key)
    return out


def luck_z(expected: float, received: int) -> Optional[float]:
    if expected < 1.0:
        return None
    return (received - expected) / math.sqrt(expected)


def empirical_percentile(z: float, quantiles: list[float]) -> float:
    """Share of the population with a lower score, from stored quantiles
    (``quantiles[i]`` is the i-th percentile of everyone's z)."""
    if not quantiles:
        return round(100.0 * normal_cdf(z), 1)
    below = 0
    for q in quantiles:
        if z > q:
            below += 1
    return round(100.0 * below / len(quantiles), 1)


def score_luck(lines: list[dict], calibration: Optional[dict] = None) -> Optional[dict]:
    """The luck facts for one player from their raw lines.

    Without ``calibration`` the percentile is theoretical (how often the drop
    rates alone would give a result this good). With it, untracked lines are
    removed and the percentile is the player's place among everyone who got a
    Wrapped: "luckier than 82% of DropTracker players".
    """
    skip = excluded_pairs(calibration)
    kept = [ln for ln in lines if pair_key(ln["npc_id"], ln["item_id"]) not in skip]
    if not kept:
        return None
    scored = []
    for ln in kept:
        lam, got = float(ln["expected"]), int(ln["received"])
        scored.append(dict(
            ln,
            # P(this few or fewer): small = unusually dry.
            p_dry=poisson_cdf(got, lam),
            # P(this many or more): small = unusually lucky.
            p_lucky=1.0 - poisson_cdf(got - 1, lam) if got else 1.0,
        ))
    expected = sum(float(ln["expected"]) for ln in kept)
    received = sum(int(ln["received"]) for ln in kept)
    report: dict = {
        "lines_considered": len(kept),
        "expected": round(expected, 2),
        "received": received,
    }
    z = luck_z(expected, received)
    if z is not None:
        quantiles = (calibration or {}).get("z_quantiles") or []
        report["ratio"] = round(received / expected, 2)
        report["z"] = round(z, 3)
        report["percentile"] = empirical_percentile(z, quantiles)
        report["basis"] = "players" if quantiles else "rates"

    dry = [ln for ln in scored if ln["expected"] >= DRY_MIN_EXPECTED and ln["received"] < ln["expected"]]
    if dry:
        driest = min(dry, key=lambda ln: ln["p_dry"])
        if driest["p_dry"] < 0.5:
            report["driest"] = _public_line(driest, driest["p_dry"])
    lucky = [ln for ln in scored if ln["received"] > 0 and ln["received"] > ln["expected"]]
    if lucky:
        spoon = min(lucky, key=lambda ln: ln["p_lucky"])
        if spoon["p_lucky"] < 0.5:
            report["spooned"] = _public_line(spoon, spoon["p_lucky"])
    return report


def build_calibration(all_lines: Iterable[list[dict]]) -> dict:
    """Crowd totals per (NPC, item) and the population's luck quantiles.

    Two passes over the same lines: the first sums expected and received per
    line across everyone, which decides the exclusions; the second scores each
    player with those exclusions applied and keeps 101 quantiles of the
    result, which is all an empirical percentile needs.
    """
    players = [list(lines) for lines in all_lines]
    pairs: dict[str, list[float]] = {}
    for lines in players:
        for ln in lines:
            agg = pairs.setdefault(pair_key(ln["npc_id"], ln["item_id"]), [0.0, 0])
            agg[0] += float(ln["expected"])
            agg[1] += int(ln["received"])
    calibration = {"pairs": {k: [round(e, 3), r] for k, (e, r) in pairs.items()}}
    skip = excluded_pairs(calibration)
    zs = []
    for lines in players:
        kept = [ln for ln in lines if pair_key(ln["npc_id"], ln["item_id"]) not in skip]
        z = luck_z(sum(float(ln["expected"]) for ln in kept),
                   sum(int(ln["received"]) for ln in kept))
        if z is not None:
            zs.append(z)
    zs.sort()
    if len(zs) >= CALIBRATION_MIN_PLAYERS:
        calibration["z_quantiles"] = [
            round(zs[min(len(zs) - 1, int(i * (len(zs) - 1) / 100))], 4) for i in range(101)
        ]
    calibration["players"] = len(zs)
    calibration["excluded"] = sorted(skip)
    return calibration


def _public_line(line: dict, prob: float) -> dict:
    out = {k: line[k] for k in (
        "npc_id", "npc_name", "item_id", "item_name", "kills", "rate",
        "expected", "received",
    )}
    out["times_rate"] = round(float(line["expected"]), 2)
    out["probability"] = round(prob, 5)
    out["one_in"] = one_in(prob)
    return out


# Persona rules: (key, title, blurb, scorer). A scorer returns how strongly the
# facts fit, where 1.0 means "just meets the bar". The strongest fit wins; a
# player who meets no bar is "The Adventurer". Every reason shown on the card
# is a number the player can see elsewhere in their story.
def _persona_candidates(f: dict) -> list[tuple[float, str, str, str, list[str]]]:
    out = []
    habits = f.get("habits") or {}
    luck = f.get("luck") or {}
    ms = f.get("milestones") or {}
    loot = f.get("loot") or {}

    raid_share = loot.get("raid_share") or 0
    if raid_share:
        out.append((raid_share / 0.4, "raider", "The Raider",
                    "Most of your year was spent in raids.",
                    [f"{round(raid_share * 100)}% of your loot came from raids"]))
    slayer = (ms.get("slayer") or {}).get("tasks") or 0
    if slayer:
        out.append((slayer / 60, "slayer", "The Slayer",
                    "Turael would be proud. Probably.",
                    [f"{slayer:,} slayer tasks"]))
    pets = len(ms.get("pets") or [])
    if pets:
        out.append((pets / 3, "pet_magnet", "The Pet Magnet",
                    "Followers follow you. Literally.",
                    [f"{pets} pets this year"]))
    pct = luck.get("percentile")
    if pct is not None and pct >= 90:
        out.append((pct / 90, "spoon", "The Spoon",
                    "The drop table bent the rules for you.",
                    [f"Luckier than {pct:.0f}% of players would have been"]))
    if pct is not None and pct <= 10:
        out.append(((100 - pct) / 90, "dry", "The Unbreakable",
                    "Dry as a Kharidian desert, and you kept going.",
                    [f"Drier than {100 - pct:.0f}% of players would have been"]))
    bosses = loot.get("unique_bosses") or 0
    if bosses:
        out.append((bosses / 20, "boss_hunter", "The Boss Hunter",
                    "No boss was safe.",
                    [f"{bosses} different bosses"]))
    days = habits.get("days_active") or 0
    if days:
        out.append((days / 220, "grinder", "The Grinder",
                    "You logged in. Then you logged in again.",
                    [f"{days} days of loot", f"{(habits.get('longest_streak') or {}).get('days', 0)}-day streak"]))
    night = habits.get("night_share") or 0
    if night:
        out.append((night / 0.35, "night_owl", "The Night Owl",
                    "Gielinor never sleeps, and neither do you.",
                    [f"{round(night * 100)}% of your hours were after midnight"]))
    weekend = habits.get("weekend_share") or 0
    if weekend:
        out.append((weekend / 0.55, "weekend", "The Weekend Warrior",
                    "Monday to Friday is just the queue for Saturday.",
                    [f"{round(weekend * 100)}% of your days were weekends"]))
    pvp = (ms.get("pvp") or {}).get("kills") or 0
    if pvp:
        out.append((pvp / 40, "pker", "The Skull",
                    "The Wilderness has a new landlord.",
                    [f"{pvp:,} player kills"]))
    delve = (ms.get("delve") or {}).get("deepest") or 0
    if delve:
        out.append((delve / 8, "delver", "The Delver",
                    "Deeper. Always deeper.",
                    [f"Reached delve level {delve}"]))
    clog = ms.get("clog_slots") or 0
    if clog:
        out.append((clog / 120, "collector", "The Collector",
                    "Every slot is a story.",
                    [f"{clog:,} new collection log slots"]))
    return out


def pick_persona(facts: dict) -> dict:
    candidates = [c for c in _persona_candidates(facts) if c[0] >= 1.0]
    if not candidates:
        return {"key": "adventurer", "title": "The Adventurer",
                "blurb": "A little bit of everything, and plenty of loot.",
                "reasons": [], "strength": 0}
    strength, key, title, blurb, reasons = max(candidates, key=lambda c: c[0])
    runners = sorted((c for c in candidates if c[1] != key), key=lambda c: -c[0])[:2]
    return {
        "key": key, "title": title, "blurb": blurb, "reasons": reasons,
        "strength": round(strength, 2),
        "also": [{"key": c[1], "title": c[2]} for c in runners],
    }


# The narrative order slides appear in, and a base weight for each. Weights
# only matter when a story has more candidates than MAX_SLIDES: the
# lowest-scoring optional slides drop out, and the order stays this one.
SLIDE_ORDER = (
    ("intro", None),
    ("total_loot", None),
    ("monthly", 40),
    ("biggest_drop", 95),
    ("top_bosses", 60),
    ("luck", 85),
    ("driest", 90),
    ("spooned", 90),
    ("pets", 92),
    ("habits", 55),
    ("best_day", 45),
    ("pbs", 65),
    ("collection", 60),
    ("slayer", 50),
    ("pvp", 50),
    ("delve", 55),
    ("deaths", 45),
    ("events", 60),
    ("clan", 50),
    ("badges", 40),
    ("character", 70),
    ("persona", None),
    ("summary", None),
)


def build_slides(facts: dict) -> list[dict]:
    """Choose this player's story. Mandatory slides (weight ``None``) always
    appear; the rest appear when their facts exist, best-first up to
    MAX_SLIDES, in narrative order."""
    present = []
    for kind, weight in SLIDE_ORDER:
        score = _slide_score(kind, weight, facts)
        if score is not None:
            present.append((kind, weight, score))
    mandatory = [p for p in present if p[1] is None]
    optional = sorted((p for p in present if p[1] is not None), key=lambda p: -p[2])
    keep = {p[0] for p in mandatory} | {p[0] for p in optional[: max(0, MAX_SLIDES - len(mandatory))]}
    return [{"kind": kind, "score": round(score, 1)} for kind, _w, score in present if kind in keep]


def _slide_score(kind: str, weight: Optional[int], f: dict) -> Optional[float]:
    loot = f.get("loot") or {}
    ms = f.get("milestones") or {}
    luck = f.get("luck") or {}
    if weight is None:
        return 1000.0
    if kind == "monthly":
        return weight if len(loot.get("by_month") or []) >= 3 else None
    if kind == "biggest_drop":
        return weight if loot.get("biggest_drop") else None
    if kind == "top_bosses":
        return weight if loot.get("top_npcs") else None
    if kind == "luck":
        return weight if luck.get("percentile") is not None else None
    if kind in ("driest", "spooned"):
        line = luck.get(kind)
        if not line:
            return None
        # Rarer outcomes make better stories.
        return weight + min(10.0, -math.log10(max(line["probability"], 1e-9)) * 2)
    if kind == "pets":
        return weight + 3 * len(ms.get("pets") or []) if ms.get("pets") else None
    if kind == "habits":
        return weight if (f.get("habits") or {}).get("days_active") else None
    if kind == "best_day":
        return weight if (f.get("habits") or {}).get("best_day") else None
    if kind == "pbs":
        return weight if (ms.get("pbs") or {}).get("count") else None
    if kind == "collection":
        return weight if (ms.get("clog_slots") or ms.get("cas") or ms.get("quests")) else None
    if kind in ("slayer", "pvp", "delve", "deaths", "events", "badges"):
        block = ms.get(kind)
        if not block:
            return None
        return float(weight)
    if kind == "clan":
        return weight if (f.get("clan") or {}).get("groups") else None
    if kind == "character":
        return weight if (f.get("character") or {}).get("current") else None
    return None


# --------------------------------------------------------------------------- #
# Reads (one player, bounded on player_id indexes)
# --------------------------------------------------------------------------- #
_catalog_cache: dict = {"at": 0.0, "ids": None}


def notable_item_ids(session) -> set[int]:
    """Collection log item ids, variants folded in. Cached for an hour so a
    batch run reads the catalog once."""
    if _catalog_cache["ids"] is not None and time.time() - _catalog_cache["at"] < 3600:
        return _catalog_cache["ids"]
    from services.clan_log import load_catalog

    ids = set(load_catalog(session)["canonical"].keys())
    _catalog_cache.update(at=time.time(), ids=ids)
    return ids


def _daily_rows(session, player_id: int, year: int, through: Optional[date]):
    lo, hi = hour_bounds(year, through)
    return session.execute(
        text(
            "SELECT LEFT(date_hour, 10) AS d, SUM(total_value), SUM(drop_count) "
            "FROM player_item_hourly_totals "
            "WHERE player_id = :p AND date_hour BETWEEN :lo AND :hi "
            "GROUP BY d"
        ),
        {"p": player_id, "lo": lo, "hi": hi},
    ).fetchall()


def _kills_by_npc(session, player_id: int, year: int, through: Optional[date]) -> dict[int, int]:
    """Kills per NPC, counted by the client's kill timestamp.

    Every item a kill drops arrives as its own submission, and ``date_added``
    is the server's accept time, so one kill's items can land seconds apart.
    Counting distinct ``date_added`` (what the monthly recap's ``_true_kills``
    does) measured up to 2x the real kills on prod (Brutus: 382 vs 190). The
    first segment of ``unique_id`` (``ts-acchash-rand``) is the client's kill
    timestamp, shared by every item of one kill. Rows without one fall back to
    ``date_added``. Two kills in the same second count once, which only
    matters for NPCs far faster than any boss.
    """
    start, end = year_bounds(year, through)
    rows = session.execute(
        text(
            "SELECT d.npc_id, COUNT(DISTINCT COALESCE("
            "         SUBSTRING_INDEX(d.unique_id, '-', 1), d.date_added)) "
            "FROM drops d FORCE INDEX (ix_drops_player_id_date_added) "
            "WHERE d.player_id = :p AND d.date_added >= :s AND d.date_added < :e "
            "  AND d.hidden = 0 "
            "GROUP BY d.npc_id"
        ),
        {"p": player_id, "s": start, "e": end},
    ).fetchall()
    return {int(n): int(c) for n, c in rows if n is not None}


def _npc_names(session, npc_ids: Iterable[int]) -> dict[int, str]:
    ids = sorted({int(i) for i in npc_ids})
    if not ids:
        return {}
    rows = session.execute(
        text("SELECT npc_id, npc_name FROM npc_list WHERE npc_id IN :ids")
        .bindparams(bindparam("ids", expanding=True)),
        {"ids": ids},
    ).fetchall()
    return {int(i): n for i, n in rows if n}


def _item_names(session, item_ids: Iterable[int]) -> dict[int, str]:
    ids = sorted({int(i) for i in item_ids})
    if not ids:
        return {}
    rows = session.execute(
        text("SELECT item_id, item_name FROM items WHERE item_id IN :ids")
        .bindparams(bindparam("ids", expanding=True)),
        {"ids": ids},
    ).fetchall()
    return {int(i): n for i, n in rows if n}


def _luck_lines(session, player_id: int, year: int, through: Optional[date],
                kills: dict[int, int]) -> list[dict]:
    npc_names = _npc_names(session, kills)
    eligible = [
        n for n, k in kills.items()
        if k >= LUCK_MIN_KILLS
        and not any(bad in (npc_names.get(n) or "").lower() for bad in LUCK_EXCLUDED_NPC_NAMES)
    ]
    if not eligible:
        return []
    rates = session.execute(
        text(
            "SELECT DISTINCT npc_id, item_id, quantity, rarity * rolls "
            "FROM xenforo.dt_npc_loot "
            "WHERE npc_id IN :n AND rarity > 0 AND rarity * rolls <= :cap"
        ).bindparams(bindparam("n", expanding=True)),
        {"n": eligible, "cap": LUCK_MAX_RATE},
    ).fetchall()
    rates = [(int(n), int(i), q, float(p)) for n, i, q, p in rates]
    notable = notable_item_ids(session)
    items = sorted({r[1] for r in rates if r[1] in notable})
    if not items:
        return []
    start, end = year_bounds(year, through)
    got_rows = session.execute(
        text(
            "SELECT d.npc_id, d.item_id, COUNT(*) "
            "FROM drops d FORCE INDEX (ix_drops_player_id_date_added) "
            "WHERE d.player_id = :p AND d.date_added >= :s AND d.date_added < :e "
            "  AND d.hidden = 0 AND d.item_id IN :i "
            "GROUP BY d.npc_id, d.item_id"
        ).bindparams(bindparam("i", expanding=True)),
        {"p": player_id, "s": start, "e": end, "i": items},
    ).fetchall()
    observed = {(int(n), int(i)): int(c) for n, i, c in got_rows if n is not None}

    # Pets arrive as pet notifications (player_pets), not as drops, so a pet
    # would otherwise always read as "never received". Each pet is credited to
    # the NPC that drops it which this player killed most; a pet also present
    # as a drop row is not counted twice.
    pet_rows = _rows(session,
        "SELECT item_id, COUNT(*) FROM player_pets WHERE player_id = :p "
        "AND date_added >= :s AND date_added < :e AND item_id IS NOT NULL "
        "GROUP BY item_id", {"p": player_id, "s": start, "e": end})
    for item_id, count in pet_rows:
        sources = [r[0] for r in rates if r[1] == int(item_id)]
        if not sources:
            continue
        npc_id = max(sources, key=lambda n: kills.get(n, 0))
        key = (npc_id, int(item_id))
        observed[key] = max(observed.get(key, 0), int(count))
    return luck_lines(kills, rates, observed, notable, _item_names(session, items), npc_names)


def _scalar(session, sql: str, params: dict):
    try:
        return session.execute(text(sql), params).first()
    except Exception:
        session.rollback()
        return None


def _rows(session, sql: str, params: dict) -> list:
    try:
        return session.execute(text(sql), params).fetchall()
    except Exception:
        session.rollback()
        return []


def _since(source: str, year: int) -> Optional[str]:
    start = SOURCE_STARTS.get(source)
    if start and start.startswith(str(year)) and not start.endswith("-01"):
        return start
    return None


def _milestones(session, player_id: int, year: int, through: Optional[date]) -> dict:
    start, end = year_bounds(year, through)
    p = {"p": player_id, "s": start, "e": end}
    out: dict = {}

    pets = _rows(session,
        "SELECT pp.item_id, COALESCE(i.item_name, pp.pet_name), pp.date_added "
        "FROM player_pets pp LEFT JOIN items i ON i.item_id = pp.item_id "
        "WHERE pp.player_id = :p AND pp.date_added >= :s AND pp.date_added < :e "
        "ORDER BY pp.date_added", p)
    if pets:
        out["pets"] = [
            {"item_id": int(i) if i else None, "name": n, "date": d.date().isoformat() if d else None}
            for i, n, d in pets
        ]

    row = _scalar(session,
        "SELECT COUNT(*) FROM collection WHERE player_id = :p "
        "AND date_added >= :s AND date_added < :e", p)
    if row and row[0]:
        out["clog_slots"] = int(row[0])
    row = _scalar(session,
        "SELECT COUNT(*) FROM combat_achievement WHERE player_id = :p "
        "AND date_added >= :s AND date_added < :e", p)
    if row and row[0]:
        out["cas"] = int(row[0])
    row = _scalar(session,
        "SELECT COUNT(*), MAX(quest_points) FROM quest_completions WHERE player_id = :p "
        "AND date_added >= :s AND date_added < :e", p)
    if row and row[0]:
        out["quests"] = int(row[0])
        if row[1]:
            out["quest_points"] = int(row[1])

    pb_rows = _rows(session,
        "SELECT pb.npc_id, n.npc_name, pb.team_size, pb.personal_best, pb.date_added "
        "FROM personal_best pb LEFT JOIN npc_list n ON n.npc_id = pb.npc_id "
        "WHERE pb.player_id = :p AND pb.date_added >= :s AND pb.date_added < :e "
        "  AND pb.new_pb = 1 AND pb.personal_best > 0 "
        "ORDER BY pb.date_added", p)
    if pb_rows:
        out["pbs"] = {"count": len(pb_rows), **_best_pb_improvement(pb_rows)}

    slayer = _rows(session,
        "SELECT master_name, MAX(streak), COUNT(*) FROM slayer_task_completions "
        "WHERE player_id = :p AND date_added >= :s AND date_added < :e "
        "GROUP BY master_name ORDER BY COUNT(*) DESC", p)
    if slayer:
        out["slayer"] = {
            "tasks": sum(int(c) for _m, _s, c in slayer),
            "top_master": slayer[0][0],
            "best_streak": max(int(s or 0) for _m, s, _c in slayer),
            "since": _since("slayer", year),
        }

    deaths = _rows(session,
        "SELECT COALESCE(region_name, location), COUNT(*) "
        "FROM player_deaths WHERE player_id = :p AND date_added >= :s AND date_added < :e "
        "GROUP BY 1 ORDER BY COUNT(*) DESC", p)
    if deaths:
        # No GP figure: ``value_lost`` holds the value of everything at risk
        # (1.2B for an Inferno death in full gear), not what was lost.
        out["deaths"] = {
            "count": sum(int(c) for _l, c in deaths),
            "top_place": deaths[0][0],
            "top_place_count": int(deaths[0][1]),
            "since": _since("deaths", year),
        }

    row = _scalar(session,
        "SELECT COUNT(*), SUM(total_value) FROM pvp_kills WHERE player_id = :p "
        "AND kind = 'kill' AND hidden = 0 AND date_added >= :s AND date_added < :e", p)
    if row and row[0]:
        out["pvp"] = {"kills": int(row[0]), "loot": int(row[1] or 0), "since": _since("pvp", year)}

    row = _scalar(session,
        "SELECT deepest_level FROM player_deepest_delve WHERE player_id = :p "
        "AND achieved_at >= :s AND achieved_at < :e", p)
    if row and row[0]:
        out["delve"] = {"deepest": int(row[0])}

    ev = _rows(session,
        "SELECT e.id, e.name, m.team_id, "
        "  (SELECT COUNT(*) + 1 FROM web_event_teams t2 "
        "    WHERE t2.event_id = e.id AND t2.score > t.score) AS place, "
        "  (SELECT COUNT(*) FROM web_event_teams t3 WHERE t3.event_id = e.id) AS teams, "
        "  e.status "
        "FROM web_event_team_members m "
        "JOIN web_events e ON e.id = m.event_id "
        "JOIN web_event_teams t ON t.id = m.team_id "
        "WHERE m.player_id = :p AND e.status IN ('active', 'past') "
        "  AND COALESCE(e.starts_at, e.created_at) >= :s "
        "  AND COALESCE(e.starts_at, e.created_at) < :e", p)
    if ev:
        done = [r for r in ev if r[5] == "past" and int(r[4] or 0) > 1]
        row = _scalar(session,
            "SELECT COUNT(*) FROM web_event_completions WHERE player_id = :p "
            "AND status IN ('auto', 'confirmed', 'manual') "
            "AND created_at >= :s AND created_at < :e", p)
        out["events"] = {
            "count": len({int(r[0]) for r in ev}),
            "tasks": int(row[0]) if row and row[0] else 0,
            "wins": sum(1 for r in done if int(r[3]) == 1),
            "podiums": sum(1 for r in done if int(r[3]) <= 3),
        }

    badges = _rows(session,
        "SELECT b.name, b.icon_url, COUNT(*) FROM player_badges pb "
        "JOIN badges b ON b.badge_id = pb.badge_id "
        "WHERE pb.player_id = :p AND pb.awarded_at >= :s AND pb.awarded_at < :e "
        "  AND pb.status <> 'revoked' "
        "GROUP BY b.name, b.icon_url ORDER BY COUNT(*) DESC", p)
    if badges:
        out["badges"] = {
            "total": sum(int(c) for _n, _i, c in badges),
            "top": [{"name": n, "icon_url": i, "count": int(c)} for n, i, c in badges[:6]],
        }

    row = _scalar(session,
        "SELECT COUNT(*) FROM clan_log_firsts WHERE player_id = :p "
        "AND obtained_at >= :s AND obtained_at < :e", p)
    if row and row[0]:
        out["clan_log_firsts"] = int(row[0])

    names = _rows(session,
        "SELECT old_name FROM player_name_changes WHERE player_id = :p "
        "AND created_at >= :s AND created_at < :e ORDER BY created_at", p)
    if names:
        out["former_names"] = [n for (n,) in names if n]
    return out


def _best_pb_improvement(rows) -> dict:
    """The biggest time cut of the year: per boss and team size, the first new
    PB of the year against the last. ``personal_best`` is milliseconds."""
    series: dict[tuple, list] = {}
    names: dict = {}
    for npc_id, npc_name, team, best_ms, _when in rows:
        key = (int(npc_id), str(team or "Solo"))
        series.setdefault(key, []).append(int(best_ms))
        names[key] = npc_name
    best = None
    for key, times in series.items():
        if len(times) < 2:
            continue
        cut = max(times) - min(times)
        if cut > 0 and (best is None or cut > best[1]):
            best = (key, cut, max(times), min(times))
    out: dict = {"bosses": len({k[0] for k in series})}
    if best:
        (npc_id, team), cut, first_ms, last_ms = best
        out["best_improvement"] = {
            "npc_id": npc_id, "npc_name": names.get((npc_id, team)), "team_size": team,
            "from_ms": first_ms, "to_ms": last_ms, "cut_ms": cut,
        }
    return out


def _character(session, player_id: int, year: int, through: Optional[date]) -> dict:
    out: dict = {}
    row = _scalar(session,
        "SELECT COALESCE(pinned_model_fingerprint, model_fingerprint) "
        "FROM player_state WHERE player_id = :p", {"p": player_id})
    if row and row[0]:
        out["current"] = row[0]
    start, end = year_bounds(year, through)
    looks = _rows(session,
        "SELECT l.model_fingerprint, pb.date_added FROM personal_best_loadouts l "
        "JOIN personal_best pb ON pb.id = l.pb_id "
        "WHERE pb.player_id = :p AND pb.date_added >= :s AND pb.date_added < :e "
        "  AND l.model_fingerprint IS NOT NULL "
        "ORDER BY pb.date_added", {"p": player_id, "s": start, "e": end})
    if looks:
        first_fp, first_at = looks[0]
        last_fp, last_at = looks[-1]
        if first_fp != last_fp:
            out["then"] = {"fingerprint": first_fp, "date": first_at.date().isoformat() if first_at else None}
            out["now"] = {"fingerprint": last_fp, "date": last_at.date().isoformat() if last_at else None}
    return out


def _user_timezone(session, player_id: int) -> Optional[str]:
    row = _scalar(session,
        "SELECT uc.config_value FROM players p "
        "JOIN user_configurations uc ON uc.user_id = p.user_id "
        "WHERE p.player_id = :p AND uc.config_key = 'recap_timezone'", {"p": player_id})
    return row[0] if row and row[0] else None


def shift_hours(by_hour: list[int], tz_name: Optional[str], year: int) -> tuple[list[int], str]:
    """Rotate a UTC hour histogram into the player's own clock. The offset is
    taken at mid-year, so DST shifts at most one hour for half the year; good
    enough for "you play in the evenings", and labelled with the zone used."""
    if not tz_name:
        return list(by_hour), "UTC"
    try:
        from zoneinfo import ZoneInfo

        offset = datetime(year, 7, 1, tzinfo=ZoneInfo(tz_name)).utcoffset()
        shift = int(round(offset.total_seconds() / 3600)) if offset else 0
    except Exception:
        return list(by_hour), "UTC"
    return [by_hour[(h - shift) % 24] for h in range(24)], tz_name


# --------------------------------------------------------------------------- #
# Annual rank (Redis)
# --------------------------------------------------------------------------- #
def annual_board_key(year: int, through_month: int) -> str:
    return f"wrapped:board:{year}:{through_month:02d}"


def annual_rank(player_id: int, year: int, through_month: int = 12) -> Optional[dict]:
    """Position on the union of the year's monthly loot boards. The union is
    built once per (year, last month) and kept six hours, so a batch run
    builds it once."""
    try:
        from web_api.common import _rc, leaderboard_key

        conn = _rc()
        if conn is None:
            return None
        key = annual_board_key(year, through_month)
        if not conn.exists(key):
            months = [leaderboard_key(year * 100 + m) for m in range(1, through_month + 1)]
            conn.zunionstore(key, months)
            conn.expire(key, 6 * 3600)
        rank = conn.zrevrank(key, str(player_id))
        if rank is None:
            return None
        size = int(conn.zcard(key))
        return {
            "position": int(rank) + 1,
            "of": size,
            "top_percent": round(100.0 * (int(rank) + 1) / size, 1) if size else None,
        }
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Compose
# --------------------------------------------------------------------------- #
def _month_cards(session, player_id: int, year: int, through: Optional[date],
                 persist: bool) -> list[tuple[str, dict]]:
    """Every month of the year with a card: stored, or computed (and stored,
    when closed and ``persist``). The open month is computed and never
    stored."""
    last_month = 12 if through is None else through.month
    months = []
    for m in range(1, last_month + 1):
        period = f"{year}-{m:02d}"
        stored = recap.load_snapshot(session, recap.SCOPE_PLAYER, player_id, period)
        if stored:
            months.append((period, stored))
            continue
        payload = recap.compute_player_month(session, player_id, period)
        if not payload:
            continue
        if persist and recap.period_closed(period):
            recap.save_snapshot(session, recap.SCOPE_PLAYER, player_id, period, payload)
            session.commit()
        months.append((period, payload))
    return months


RAID_NAME_MARKERS = ("chambers of xeric", "theatre of blood", "tombs of amascut", "fractured archive")


def compute_player_wrapped(
    session,
    player_id: int,
    year: int,
    *,
    through: Optional[date] = None,
    persist_months: bool = True,
    calibration: Optional[dict] = None,
) -> Optional[dict]:
    """The Wrapped payload for one player, or ``None`` when they opted out of
    public display or the year is too quiet for a story."""
    if recap._player_is_hidden(player_id):
        return None
    months = _month_cards(session, player_id, year, through, persist_months)
    folded = recap.fold_months(recap.SCOPE_PLAYER, months, str(year))
    if not folded or int(folded["totals"].get("drops") or 0) < MIN_DROPS_FOR_WRAPPED:
        return None

    names = recap._player_names(session, [player_id])
    kills = _kills_by_npc(session, player_id, year, through)
    lines = _luck_lines(session, player_id, year, through, kills)
    if calibration is None:
        calibration = load_calibration(session, year)
    habits = daily_stats(_daily_rows(session, player_id, year, through)) or {}
    tz = _user_timezone(session, player_id)
    by_hour, tz_used = shift_hours(folded["activity"]["by_hour"], tz, year)
    hours_total = sum(by_hour)
    if hours_total:
        habits["prime_hour"] = max(range(24), key=lambda h: by_hour[h])
        habits["night_share"] = round(sum(by_hour[h] for h in range(0, 5)) / hours_total, 3)
        habits["by_hour"] = by_hour
        habits["timezone"] = tz_used
    if folded["activity"].get("by_weekday"):
        wk = folded["activity"]["by_weekday"]
        if sum(wk):
            habits["top_weekday"] = WEEKDAY_NAMES[max(range(7), key=lambda d: wk[d])]

    top_npcs = folded.get("top_npcs") or []
    raid_loot = sum(n["loot"] for n in top_npcs
                    if any(m in (n.get("name") or "").lower() for m in RAID_NAME_MARKERS))
    total_loot = int(folded["totals"].get("loot") or 0)
    through_month = 12 if through is None else through.month

    facts: dict = {
        "loot": {
            "total": total_loot,
            "drops": int(folded["totals"].get("drops") or 0),
            "ehb": folded["totals"].get("ehb"),
            "by_month": folded.get("by_month") or [],
            "peak_month": folded.get("peak_month"),
            "biggest_drop": folded.get("biggest_drop"),
            "top_items": (folded.get("top_items") or [])[:6],
            "top_npcs": [dict(n, kills=kills.get(int(n["npc_id"]), n.get("kills", 0)))
                         for n in top_npcs[:6]] if folded.get("npc_data_available") else [],
            "unique_bosses": sum(1 for k in kills.values() if k >= 5),
            "raid_share": round(raid_loot / total_loot, 3) if total_loot else 0,
            "kills_tracked": sum(kills.values()),
        },
        "rank": annual_rank(player_id, year, through_month),
        "habits": habits,
        "luck": score_luck(lines, calibration) or {},
        "milestones": _milestones(session, player_id, year, through),
        "clan": {"groups": recap._player_groups(session, player_id, limit=3)},
        "character": _character(session, player_id, year, through),
    }
    facts["persona"] = pick_persona(facts)
    return {
        "scope": SCOPE_WRAPPED,
        "version": WRAPPED_VERSION,
        "year": year,
        "through": (through or date(year, 12, 31)).isoformat(),
        "complete": through is None or through >= date(year, 12, 31),
        "subject": {"id": player_id, "name": names.get(player_id)},
        "facts": facts,
        "slides": build_slides(facts),
        # Raw expected/received per line, kept so the batch can recalibrate
        # every story against the whole population without recomputing it.
        "luck_lines": lines,
        "calibrated": bool((calibration or {}).get("z_quantiles")),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


def rescore(payload: dict, calibration: Optional[dict]) -> dict:
    """Re-run the luck scoring, persona and slide choice on a stored payload
    with new calibration. Everything else in the story is unchanged."""
    facts = payload["facts"]
    facts["luck"] = score_luck(payload.get("luck_lines") or [], calibration) or {}
    facts["persona"] = pick_persona(facts)
    payload["slides"] = build_slides(facts)
    payload["calibrated"] = bool((calibration or {}).get("z_quantiles"))
    return payload


# The population calibration lives beside the stories, as one row.
SCOPE_WRAPPED_META = "wrapped_meta"


def load_calibration(session, year: int) -> Optional[dict]:
    return recap.load_snapshot(session, SCOPE_WRAPPED_META, 0, str(year))


def save_calibration(session, year: int, calibration: dict):
    return recap.save_snapshot(session, SCOPE_WRAPPED_META, 0, str(year), calibration)


def save_wrapped(session, player_id: int, year: int, payload: dict):
    return recap.save_snapshot(session, SCOPE_WRAPPED, player_id, str(year), payload)


def load_wrapped(session, player_id: int, year: int) -> Optional[dict]:
    return recap.load_snapshot(session, SCOPE_WRAPPED, player_id, str(year))
