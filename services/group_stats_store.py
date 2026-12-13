"""Clan stats XP, levels, kill counts, EHP and EHB from our own snapshots
(tracker t421, ticket #589).

`services.group_stats` used to ask Wise Old Man for these. WOM measures a
period from the first snapshot it holds inside it, and it only holds one when
somebody asks it to update the player, so an active member WOM had not been
asked about all month showed nothing. ``player_stat_snapshots`` is written by
the plugin's state sync and by our hiscores poller, so it has a reading for
nearly every member, WOM-linked clan or not.

Two answers, in the shapes `group_stats` already folds:

* :func:`period_gains` -> ``{player_id: {metric: [gained, start, end]}}``
  (the ``recap_wom_gains.metrics`` shape: WOM metric slugs, only positive
  gains).
* :func:`current_totals` -> ``{player_id: {"skills": {metric: [xp, level]},
  "bosses": {metric: kc}, "activities": {metric: score}, "ehp", "ehb"}}``
  (the all-time view).

The rule from `services.player_stats` holds: a metric we cannot measure at
both ends is left out. Unknown is never reported as zero, and a figure we
never saw at the start is never taken as a start of zero.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional

#: How old a reading from before a period may be and still count as the
#: player's standing on its first day. Longer than the hiscores poller's
#: usual gap, short enough that weeks of play nobody recorded are not
#: credited to the period.
MAX_BASELINE_AGE = timedelta(days=7)

#: A window that ends this close to now is read with the fast "latest
#: reading" path.
_NOW_SLACK = timedelta(minutes=5)

OVERALL = "overall"


def _flat(reading: dict) -> Dict[str, int]:
    """``{WOM slug: value}`` over a reading's skills (without ``overall``)
    and activities (bosses included; only counts we have)."""
    from services import wom_format as fmt

    out: Dict[str, int] = dict(fmt.wom_skills(reading))
    for metric, value in (reading.get("activities") or {}).items():
        if isinstance(value, int):
            out[metric] = value
    return out


def _score_all(readings: List[dict]) -> List[Optional[dict]]:
    """EHP/EHB scores for many readings through the shared score cache
    (`services.score_cache`: this process, then Redis, then the algorithm).
    A failure scores nothing rather than failing the page."""
    try:
        from services.score_cache import score_many

        return score_many(readings)
    except Exception:
        return [None] * len(readings)


def _same_type(first: dict, last: dict) -> dict:
    """``first`` as scored under ``last``'s account type, so a type learned
    between the two readings does not read as hours gained."""
    first = dict(first)
    first["account_type"] = last.get("account_type")
    return first


def gains_between(first: dict, last: dict, score_start: Optional[dict] = None,
                  score_end: Optional[dict] = None) -> Dict[str, list]:
    """``{metric: [gained, start, end]}`` from one player's two readings.

    Pure apart from the EHP/EHB scoring. A skill is measured only where both
    readings have a positive figure (a plugin row writes 0 for a skill it
    could not read); a boss or activity only where both have a count.
    ``overall`` is the sum over the skills measured. EHP and EHB are summed
    the same way, per skill and per boss measured at both ends, so a boss the
    first reading did not know about does not show up as hours gained. Both
    readings are scored under the later reading's account type; pass the
    scores in when they were worked out in bulk.
    """
    from services import wom_format as fmt

    start, end = _flat(first), _flat(last)
    out: Dict[str, list] = {}
    xp_start = xp_end = 0
    measured_skills: List[str] = []
    for metric, finish in end.items():
        begin = start.get(metric)
        if begin is None:
            continue
        is_skill = metric in fmt.SKILLS
        if is_skill:
            if begin <= 0 or finish <= 0:
                continue
            measured_skills.append(metric)
            xp_start += begin
            xp_end += finish
        gained = finish - begin
        if gained > 0:
            out[metric] = [int(gained), int(begin), int(finish)]
    if measured_skills and xp_end > xp_start:
        out[OVERALL] = [int(xp_end - xp_start), int(xp_start), int(xp_end)]

    if score_start is None or score_end is None:
        score_start, score_end = _score_all([_same_type(first, last), last])
    if score_start and score_end:
        ehp = sum(score_end["ehp_map"].get(s, 0) - score_start["ehp_map"].get(s, 0)
                  for s in measured_skills)
        both = set(score_start["kills"]) & set(score_end["kills"])
        ehb = sum(score_end["ehb_map"].get(b, 0) - score_start["ehb_map"].get(b, 0) for b in both)
        for metric, value, begin, finish in (
            ("ehp", ehp, score_start["ehp"], score_end["ehp"]),
            ("ehb", ehb, score_start["ehb"], score_end["ehb"]),
        ):
            if value > 0:
                out[metric] = [round(float(value), 4), round(float(begin), 4), round(float(finish), 4)]
    return out


def period_gains(session, player_ids: Iterable[int], start: datetime, end: datetime,
                 now: Optional[datetime] = None) -> Dict[int, Dict[str, list]]:
    """Every member's gains over ``[start, end)``.

    The baseline is the player's standing when the window opened
    (`utils.stat_snapshots.baseline_readings`, up to `MAX_BASELINE_AGE`
    old); a player with no reading that recent is measured from their first
    reading inside the window instead, as Wise Old Man would. The end is
    their latest reading by ``end``. A player with no reading in the window,
    or nothing gained, is absent.
    """
    from utils import stat_snapshots as store

    ids = sorted({int(p) for p in player_ids})
    if not ids or end <= start:
        return {}
    now = now or datetime.utcnow()
    closing = min(end, now)
    if closing >= now - _NOW_SLACK:
        lasts = store.readings_now(session, ids, now)
    else:
        lasts = store.readings_at(session, ids, closing)
    # Nobody whose latest reading predates the window moved inside it.
    moved = [pid for pid, reading in lasts.items() if reading["taken_at"] >= start]
    if not moved:
        return {}
    firsts = store.baseline_readings(session, moved, start, MAX_BASELINE_AGE)
    late = [pid for pid in moved if pid not in firsts]
    if late:
        firsts.update(store.first_readings_in_window(session, late, start, closing))

    pairs = [(pid, firsts[pid], lasts[pid]) for pid in moved
             if pid in firsts and firsts[pid]["taken_at"] < lasts[pid]["taken_at"]]
    scores = _score_all([_same_type(first, last) for _pid, first, last in pairs]
                        + [last for _pid, _first, last in pairs])
    out: Dict[int, Dict[str, list]] = {}
    for i, (pid, first, last) in enumerate(pairs):
        metrics = gains_between(first, last, scores[i], scores[len(pairs) + i])
        if metrics:
            out[pid] = metrics
    return out


def current_totals(session, player_ids: Iterable[int],
                   now: Optional[datetime] = None) -> Dict[int, dict]:
    """Every member's current standing, for the all-time view."""
    from services import wom_format as fmt
    from utils import stat_snapshots as store

    ids = sorted({int(p) for p in player_ids})
    if not ids:
        return {}
    readings = store.readings_now(session, ids, now)
    pids = list(readings)
    out: Dict[int, dict] = {}
    for pid, score in zip(pids, _score_all([readings[pid] for pid in pids])):
        reading = readings[pid]
        if score is None or not score["skills"]:
            continue
        levels = score["levels"]
        bosses = set(score["bosses"])
        skills = {metric: [int(xp), int(levels.get(metric, 1))]
                  for metric, xp in score["skills"].items() if xp > 0}
        skills[OVERALL] = [int(score["exp"]), int(score["total_level"])]
        activities = {metric: int(value) for metric, value in (reading.get("activities") or {}).items()
                      if isinstance(value, int) and value > 0 and metric not in bosses
                      and metric in fmt.ACTIVITIES}
        out[pid] = {
            "skills": skills,
            "bosses": {boss: int(kc) for boss, kc in score["kills"].items() if kc > 0},
            "activities": activities,
            "ehp": round(float(score["ehp"]), 2),
            "ehb": round(float(score["ehb"]), 2),
        }
    return out
