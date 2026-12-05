"""What is worked out from a player's stat history: gains per period, records,
achievements, and who joined or left a clan.

The stat writers (`utils.stat_snapshots`) only say "this player changed"
(`mark_dirty`); one loop in ``droptracker-player-updates`` then derives the
rest for that player (`derive_player`). Nothing here runs on submission
intake or inside the hiscores poller's request path.

Where it lands (and what the WOM-shaped API reads, data_api/routes/wom.py):

* **Gains per period** (day, week, month, year), in Redis: one sorted set per
  period and metric, ``wom:delta:z:{period}:{metric}`` (player id -> gained),
  which is what a leaderboard is; ``wom:delta:p:{period}`` (hash, player id ->
  their gains as JSON) and ``wom:delta:seen:{period}`` (player id -> when).
  As on Wise Old Man, a player's figure is as of the last time they were
  derived; `prune_deltas` drops figures older than their own period.
* **Records** (``player_records``): the highest gain ever seen per period and
  metric.
* **Achievements** (``player_achievements``): WOM's definitions
  (data/efficiency/achievements.json). One held the first time we look has no
  known date; one crossed between two looks is dated at the second, with the
  gap between them as its accuracy.
* **Group activity** (``group_activity``): `sync_group_activity` compares each
  clan's roster and roles with the last look.

``five_min`` (WOM's fifth period) is not derived: our readings are not that
frequent, so a five-minute gain would mean nothing.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

log = logging.getLogger(__name__)

DIRTY_KEY = "stats:dirty"           # sorted set: player id -> when it was marked
SETTLE_SECONDS = 5
STATE_KEY = "wom:derived"            # hash: player id -> last derived values (JSON)
#: Everyone's EHP, EHB and their sum, for the efficiency leaderboard.
EFFICIENCY_ZSETS = {"ehp": "wom:eff:ehp", "ehb": "wom:eff:ehb", "ehp+ehb": "wom:eff:both"}
PERIOD_SECONDS = {"day": 86400, "week": 7 * 86400, "month": 31 * 86400, "year": 365 * 86400}
PERIODS = tuple(PERIOD_SECONDS)
ACHIEVEMENTS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "data", "efficiency", "achievements.json")
SKILL_EXP_AT_99 = 13_034_431
_UNKNOWN = -1


def delta_zset(period: str, metric: str) -> str:
    return f"wom:delta:z:{period}:{metric}"


def delta_hash(period: str) -> str:
    return f"wom:delta:p:{period}"


def delta_seen(period: str) -> str:
    return f"wom:delta:seen:{period}"


def mark_dirty(player_id: int) -> None:
    """Say a player's stats changed. Best effort and never raises: a missed
    mark only delays that player's derived numbers until their next change."""
    try:
        import time

        from utils.redis import redis_client

        # Scored by time: the loop leaves a mark alone for a few seconds, so
        # the reading that caused it has been committed before it is read.
        redis_client.client.zadd(DIRTY_KEY, {int(player_id): time.time()})
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Achievement definitions (pure)
# --------------------------------------------------------------------------- #

_lock = threading.Lock()
_loaded: Dict[str, Any] = {"mtime": None, "definitions": []}
_MEASURE = {"skill": "experience", "boss": "kills", "activity": "score", "computed": "value"}


def _format_number(value: int) -> str:
    """WOM's ``formatNumber(n, true)``: 50m, 1b, 4.6b, 15k."""
    for size, suffix in ((1_000_000_000, "b"), (1_000_000, "m"), (1_000, "k")):
        if value >= size:
            text = f"{value / size:.2f}".rstrip("0").rstrip(".")
            return f"{text}{suffix}"
    return str(value)


def achievement_name(template: str, threshold: int, level: Optional[int] = None) -> str:
    """WOM's ``getHydratedAchievementName``."""
    if level is not None:
        shown = str(level)
    elif threshold < 1000:
        shown = str(threshold)
    elif threshold <= 10_000:
        shown = f"{threshold / 1000:g}k"
    elif threshold == SKILL_EXP_AT_99:
        shown = "99"
    else:
        shown = _format_number(threshold)
    name = template.replace("{threshold}", shown).replace("{level}", shown)
    return name.replace("Base 99 Stats", "Maxed Overall") if name.startswith("Base 99 Stats") else name


def build_definitions(templates: Iterable[Mapping[str, Any]], kind_of, real_skill_count: int,
                      xp_for_level) -> List[dict]:
    """Every achievement, from WOM's templates. ``kind_of(metric)`` is the
    metric's kind (skill / boss / activity / computed) or None for a metric
    we do not know, whose achievements are left out."""
    out = []
    for template in templates:
        metric = template["metric"]
        kind = kind_of(metric)
        if kind is None:
            continue
        measure = template.get("measure") or _MEASURE[kind]
        if template.get("kind") == "base":
            for level in template["levels"]:
                cap = xp_for_level(level)
                out.append({"name": achievement_name(template["name"], 0, level), "metric": metric,
                            "measure": measure, "threshold": cap * real_skill_count, "base_cap": cap})
            continue
        for threshold in template["thresholds"]:
            out.append({"name": achievement_name(template["name"], threshold), "metric": metric,
                        "measure": measure, "threshold": threshold})
    return out


def definitions() -> List[dict]:
    """WOM's achievement list, reloaded when the file changes on disk."""
    from services import wom_format as fmt
    from utils import efficiency
    from utils.xp_history import xp_for_level

    mtime = os.path.getmtime(ACHIEVEMENTS_PATH)
    with _lock:
        if _loaded["mtime"] != mtime:
            with open(ACHIEVEMENTS_PATH) as handle:
                templates = json.load(handle)["templates"]
            bosses = list(efficiency.tables()["bosses"])
            _loaded["definitions"] = build_definitions(
                templates, lambda metric: fmt.metric_kind(metric, bosses),
                len(fmt.SKILLS) - 1, xp_for_level)
            _loaded["mtime"] = mtime
        return _loaded["definitions"]


def achievement_value(definition: Mapping[str, Any], values: Mapping[str, float],
                      skills: Mapping[str, int]) -> float:
    """What a player has towards one achievement. For "Base N Stats" that is
    every skill's XP counted up to level N; otherwise the metric's figure."""
    cap = definition.get("base_cap")
    if cap is not None:
        return sum(min(xp, cap) for xp in skills.values())
    return values.get(definition["metric"], _UNKNOWN)


# --------------------------------------------------------------------------- #
# The derivation (pure)
# --------------------------------------------------------------------------- #

def flat_values(reading: Mapping[str, Any], score: Mapping[str, Any]) -> Dict[str, float]:
    """One number per metric: XP, kills, score, and EHP / EHB."""
    from services import wom_format as fmt

    out: Dict[str, float] = {}
    for skill in fmt.SKILLS:
        out[skill] = fmt.raw_value(reading, skill, "skill")
    for boss in score["bosses"]:
        out[boss] = fmt.raw_value(reading, boss, "boss")
    for activity in fmt.ACTIVITIES:
        out[activity] = fmt.raw_value(reading, activity, "activity")
    out["ehp"], out["ehb"] = score["ehp"], score["ehb"]
    return out


def gains(start: Mapping[str, float], end: Mapping[str, float]) -> Dict[str, float]:
    """Metrics that moved between two sets of values, and by how much."""
    from services.wom_format import gained_between

    out = {}
    for metric, value in end.items():
        gained = gained_between(start.get(metric, _UNKNOWN), value)
        if gained > 0:
            out[metric] = round(gained, 5) if metric in ("ehp", "ehb") else gained
    return out


def new_records(period_gains: Mapping[str, Mapping[str, float]],
                held: Mapping[Tuple[str, str], float]) -> List[Tuple[str, str, float]]:
    """``(period, metric, value)`` for every gain that beats the record held."""
    out = []
    for period, moved in period_gains.items():
        for metric, gained in moved.items():
            if gained > held.get((period, metric), 0):
                out.append((period, metric, gained))
    return out


def new_achievements(values: Mapping[str, float], skills: Mapping[str, int], taken_at: datetime,
                     previous: Optional[Mapping[str, Any]], held: Iterable[str],
                     definition_list: Optional[List[dict]] = None) -> List[dict]:
    """Achievements a player now holds and did not before.

    ``previous`` is what the last derivation saw (``{"at", "values",
    "skills"}``) or None the first time. With no previous look, or where the
    previous look already met the threshold (a definition added since), or
    where the metric was unknown then, the date is unknown: ``achieved_at``
    None. Otherwise it was crossed between the two looks.
    """
    held = set(held)
    out = []
    for definition in definition_list if definition_list is not None else definitions():
        if definition["name"] in held:
            continue
        if achievement_value(definition, values, skills) < definition["threshold"]:
            continue
        achieved_at, accuracy = None, _UNKNOWN
        if previous is not None:
            before = achievement_value(definition, previous.get("values") or {}, previous.get("skills") or {})
            known_before = definition.get("base_cap") is not None or \
                (previous.get("values") or {}).get(definition["metric"], _UNKNOWN) > _UNKNOWN
            if known_before and before < definition["threshold"]:
                achieved_at = taken_at
                accuracy = max(0, int((taken_at - previous["at"]).total_seconds() * 1000))
        out.append({**definition, "achieved_at": achieved_at, "accuracy": accuracy})
    return out


def roster_changes(before: Optional[Mapping[str, Optional[str]]],
                   now: Mapping[str, Optional[str]]) -> List[Tuple[str, str, Optional[str]]]:
    """``(player id, type, role)`` for a clan's roster since the last look:
    joined, left, changed_role. Nothing on the first look (there is no
    "before" to compare with, and announcing the whole clan as joined would
    be noise)."""
    if before is None:
        return []
    out = []
    for player, role in now.items():
        if player not in before:
            out.append((player, "joined", role))
        elif (before[player] or None) != (role or None) and role:
            out.append((player, "changed_role", role))
    for player, role in before.items():
        if player not in now:
            out.append((player, "left", role))
    return out


# --------------------------------------------------------------------------- #
# Doing it (database + Redis)
# --------------------------------------------------------------------------- #

def _decode(raw) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def derive_player(session, redis_conn, player_id: int, now: Optional[datetime] = None) -> dict:
    """Work out one player's gains, records and achievements from their
    readings as they stand. Returns counts for the log. The caller commits."""
    from sqlalchemy import text

    from services import wom_format as fmt
    from utils import efficiency, stat_snapshots as store

    now = now or datetime.utcnow()
    reading = store.reading_at(session, player_id, now)
    if reading is None:
        return {"skipped": 1}
    score = fmt.scored(reading, efficiency)
    values = flat_values(reading, score)
    skills = dict(score["skills"])

    period_gains: Dict[str, Dict[str, float]] = {}
    for period, seconds in PERIOD_SECONDS.items():
        start = now - timedelta(seconds=seconds)
        if reading["taken_at"] < start:
            period_gains[period] = {}          # nothing new inside the period
            continue
        first = store.first_readings_in_window(session, [player_id], start, now).get(player_id)
        if first is None:
            period_gains[period] = {}
            continue
        period_gains[period] = gains(flat_values(first, fmt.scored(first, efficiency)), values)

    held_records = {(period, metric): value for period, metric, value in session.execute(text(
        "SELECT period, metric, value FROM player_records WHERE player_id = :p"), {"p": player_id}).fetchall()}
    records = new_records(period_gains, held_records)
    for period, metric, value in records:
        session.execute(text(
            "INSERT INTO player_records (player_id, period, metric, value, updated_at) "
            "VALUES (:p, :period, :metric, :value, :at) "
            "ON DUPLICATE KEY UPDATE value = VALUES(value), updated_at = VALUES(updated_at)"),
            {"p": player_id, "period": period, "metric": metric, "value": value, "at": reading["taken_at"]})

    previous = _decode(redis_conn.hget(STATE_KEY, player_id))
    if previous is not None:
        try:
            previous["at"] = datetime.fromisoformat(previous["at"])
        except (KeyError, TypeError, ValueError):
            previous = None
    held = [name for (name,) in session.execute(text(
        "SELECT name FROM player_achievements WHERE player_id = :p"), {"p": player_id}).fetchall()]
    earned = new_achievements(values, skills, reading["taken_at"], previous, held)
    for item in earned:
        session.execute(text(
            "INSERT IGNORE INTO player_achievements "
            "(player_id, name, metric, measure, threshold, achieved_at, accuracy, recorded_at) "
            "VALUES (:p, :name, :metric, :measure, :threshold, :at, :accuracy, :now)"),
            {"p": player_id, "name": item["name"], "metric": item["metric"], "measure": item["measure"],
             "threshold": item["threshold"], "at": item["achieved_at"], "accuracy": item["accuracy"], "now": now})

    pipe = redis_conn.pipeline()
    stamp = now.timestamp()
    for period in PERIODS:
        before = _decode(redis_conn.hget(delta_hash(period), player_id)) or {}
        moved = period_gains[period]
        for metric in before:
            if metric not in moved:
                pipe.zrem(delta_zset(period, metric), player_id)
        for metric, gained in moved.items():
            pipe.zadd(delta_zset(period, metric), {player_id: gained})
        if moved:
            pipe.hset(delta_hash(period), player_id, json.dumps(moved))
            pipe.zadd(delta_seen(period), {player_id: stamp})
        else:
            pipe.hdel(delta_hash(period), player_id)
            pipe.zrem(delta_seen(period), player_id)
    pipe.zadd(EFFICIENCY_ZSETS["ehp"], {player_id: score["ehp"]})
    pipe.zadd(EFFICIENCY_ZSETS["ehb"], {player_id: score["ehb"]})
    pipe.zadd(EFFICIENCY_ZSETS["ehp+ehb"], {player_id: score["ehp"] + score["ehb"]})
    pipe.hset(STATE_KEY, player_id, json.dumps({
        "at": reading["taken_at"].isoformat(),
        "values": {metric: value for metric, value in values.items() if value > 0},
        "skills": skills}))
    pipe.execute()
    return {"derived": 1, "records": len(records), "achievements": len(earned)}


def run_batch(limit: int = 50, now: Optional[datetime] = None) -> dict:
    """Derive up to ``limit`` players waiting in the dirty set. Never raises."""
    from db.models.base import Session
    from utils.redis import redis_client

    import time

    totals: Dict[str, int] = {"derived": 0}
    try:
        conn = redis_client.client
        waiting = conn.zrangebyscore(DIRTY_KEY, "-inf", time.time() - SETTLE_SECONDS, start=0, num=limit)
        if waiting:
            conn.zrem(DIRTY_KEY, *waiting)
    except Exception:
        return totals
    for raw in waiting:
        try:
            player_id = int(raw)
        except (TypeError, ValueError):
            continue
        session = Session()
        try:
            for key, count in derive_player(session, conn, player_id, now).items():
                totals[key] = totals.get(key, 0) + count
            session.commit()
        except Exception:
            session.rollback()
            totals["failed"] = totals.get("failed", 0) + 1
            log.exception("stat derivation failed for player %s", player_id)
        finally:
            session.close()
    try:
        totals["waiting"] = int(conn.zcard(DIRTY_KEY))
    except Exception:
        pass
    return totals


def prune_deltas(redis_conn, now: Optional[datetime] = None) -> int:
    """Drop gains whose player has not been derived within the period they
    cover: a "day" figure from three days ago is not a gain today. Returns
    how many figures were dropped."""
    stamp = (now or datetime.utcnow()).timestamp()
    dropped = 0
    for period, seconds in PERIOD_SECONDS.items():
        stale = redis_conn.zrangebyscore(delta_seen(period), "-inf", stamp - seconds)
        for start in range(0, len(stale), 200):
            chunk = stale[start:start + 200]
            stored = redis_conn.hmget(delta_hash(period), chunk)
            pipe = redis_conn.pipeline()
            for player, raw in zip(chunk, stored):
                for metric in (_decode(raw) or {}):
                    pipe.zrem(delta_zset(period, metric), player)
                    dropped += 1
                pipe.hdel(delta_hash(period), player)
                pipe.zrem(delta_seen(period), player)
            pipe.execute()
    return dropped


def seed_dirty(session, redis_conn) -> int:
    """Queue every player who has readings but has never been derived (a
    first run, or a lost Redis). Returns how many were queued."""
    from sqlalchemy import text

    known = {int(k) for k in redis_conn.hkeys(STATE_KEY)}
    queued, last = 0, 0
    while True:
        ids = [int(r[0]) for r in session.execute(text(
            "SELECT player_id FROM players WHERE player_id > :after ORDER BY player_id LIMIT 5000"),
            {"after": last}).fetchall()]
        if not ids:
            return queued
        last = ids[-1]
        fresh = [pid for pid in ids if pid not in known]
        if fresh:
            # Scored at zero: behind nobody, and never ahead of a real change.
            redis_conn.zadd(DIRTY_KEY, {pid: 0 for pid in fresh}, nx=True)
            queued += len(fresh)


def sync_group_activity(session, redis_conn, now: Optional[datetime] = None) -> int:
    """Compare every WOM-linked clan's roster and roles with the last look
    and record who joined, left or changed role. Returns rows written. The
    caller commits."""
    from sqlalchemy import text

    from utils.format import normalize_player_display_equivalence

    now = (now or datetime.utcnow()).replace(microsecond=0)
    written = 0
    groups = session.execute(text(
        "SELECT group_id, wom_id FROM `groups` WHERE wom_id IS NOT NULL AND group_id <> 2")).fetchall()
    for group_id, wom_id in groups:
        members = session.execute(text(
            "SELECT p.player_id, p.player_name FROM user_group_association a "
            "JOIN players p ON p.player_id = a.player_id WHERE a.group_id = :g"), {"g": group_id}).fetchall()
        if not members:
            continue
        try:
            ranks = {(k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
                     for k, v in redis_conn.hgetall(f"clanrank:{int(wom_id)}").items()}
        except Exception:
            ranks = {}
        roster = {}
        for player_id, name in members:
            roster[str(player_id)] = ranks.get(normalize_player_display_equivalence(name or "")) or None
        key = f"wom:roster:{int(group_id)}"
        before = _decode(redis_conn.get(key))
        # With no roles cached (WOM unreachable for a while) a role "change"
        # to nothing is not a change: keep the roles from the last look.
        if before is not None and not ranks:
            roster = {player: before.get(player) for player in roster}
        for player, kind, role in roster_changes(before, roster):
            session.execute(text(
                "INSERT INTO group_activity (group_id, player_id, type, role, created_at) "
                "VALUES (:g, :p, :t, :r, :at)"),
                {"g": group_id, "p": int(player), "t": kind, "r": role, "at": now})
            written += 1
        redis_conn.set(key, json.dumps(roster))
    return written
