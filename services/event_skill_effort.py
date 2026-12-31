"""Skilling effort for an event's players (suggestion #321), read side.

Reads the XP an event's tasks credited (``web_event_completions``) and prices
it with the EHP rates in ``utils/efficiency.py``, at the level each player
started the event on and for their account type. The rules (what counts, what a
kill already paid for, which events) live in ``services/event_effort.py``.

Nothing is stored and the submission path is untouched: a revoked ledger row
takes its hours with it.

What counts: ``xp_target`` tasks and the XP entries of ``loot_sweep`` tasks.
What does not: ``skill_target`` ("reach level N": its ledger row says the level
was reached, not how much was trained), item tasks with a skilling source (no
measured items-per-hour rate), and SOTW/BOTW.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Dict, Iterable, List

log = logging.getLogger(__name__)

#: Ledger statuses that are credited (services/event_point_awards uses the same).
_CREDITED = ("auto", "confirmed", "manual")

#: ``{(event_id, start, player_id): reading}``: what a player's stats were as the event
#: started. That never changes, and finding it is the only slow query here.
_start_readings: Dict[tuple, dict] = {}
_START_READINGS_MAX = 20_000
_lock = threading.Lock()


def _task_skills(tasks) -> dict:
    """``{(task_id, ledger label or None): skill}`` for tasks that credit XP.
    A loot-sweep row names its entry in ``matched_target``; an xp_target row
    has no label."""
    out: dict = {}
    for task_id, task_type, target, config in tasks:
        if task_type == "xp_target":
            skill = str(target or "").strip().lower()
            if skill:
                out[(int(task_id), None)] = skill
            continue
        try:
            from services.loot_sweep import LootSweepConfig

            entries = LootSweepConfig(json.loads(config or "{}")).metric_entries()
        except Exception:
            continue
        for entry in entries:
            if entry.get("source") == "xp" and entry.get("skill"):
                out[(int(task_id), str(entry["name"]).strip().lower())] = entry["skill"]
    return out


def _starting_stats(session, event_id: int, player_ids: List[int], start) -> Dict[int, dict]:
    """Each player's reading as the event started, else their first one in it."""
    from datetime import datetime

    from utils.stat_snapshots import first_readings_in_window, readings_at

    with _lock:
        known = {pid: _start_readings[(event_id, start, pid)] for pid in player_ids
                 if (event_id, start, pid) in _start_readings}
    missing = [pid for pid in player_ids if pid not in known]
    if not missing or start is None:
        return known
    found = readings_at(session, missing, start)
    late = [pid for pid in missing if pid not in found]
    if late:
        found.update(first_readings_in_window(session, late, start, datetime.now()))
    found = {pid: {"skills": r["skills"], "activities": r["activities"],
                   "account_type": r.get("account_type")}
             for pid, r in found.items() if r}
    with _lock:
        if len(_start_readings) + len(found) > _START_READINGS_MAX:
            _start_readings.clear()
        _start_readings.update({(event_id, start, pid): r for pid, r in found.items()})
    return {**known, **found}


def price_xp(gained: Dict[str, int], reading) -> Dict[str, float]:
    """``{skill: efficient hours}`` for the XP one player gained per skill.

    ``reading`` holds their stats at the start. A skill it does not know is
    worth 0: guessing level 1 would price it at the slowest rates in the game.
    """
    from utils import efficiency

    before = (reading or {}).get("skills") or {}
    if not before:
        return {skill: 0.0 for skill in gained}
    # The build is judged on where they ended up, so a member's first Slayer XP
    # does not leave them scored as a free player.
    after = {**before, **{s: int(before.get(s) or 0) + xp for s, xp in gained.items()}}
    kind = efficiency.algorithm_type(
        reading.get("account_type"),
        efficiency.player_build(efficiency.from_our_skills(after),
                                reading.get("activities") or {}))
    hours = {}
    for skill, xp in gained.items():
        start = int(before.get(skill) or 0)
        name = next(iter(efficiency.from_our_skills({skill: 0})))
        hours[skill] = efficiency.skill_hours(name, start, start + xp, kind) if start > 0 else 0.0
    return hours


def _ledger_rows(session, event_id: int, pids: List[int], skills: dict, feeds: dict) -> list:
    """The credited XP rows, shaped for ``event_effort.fold_xp_rows``.

    A month-long event holds tens of thousands of them, so a task that is alone
    on its skill is added up by the database. Only tasks that may share a
    report with another (or hold several entries) are read row by row.
    """
    from sqlalchemy import func

    from db.models import EventCompletion as Row
    from db.models import EventLightningAward

    single = sorted(task_id for (task_id, label), skill in skills.items()
                    if label is None and len(feeds[skill]) == 1)
    shared = sorted({task_id for task_id, _label in skills} - set(single))
    credited = (Row.source_type == "experience", Row.status.in_(_CREDITED),
                Row.player_id.in_(pids))

    # What lightning rounds added on top of the XP gained (usually nothing).
    extras = (session.query(Row.id, Row.task_id, Row.player_id,
                            func.sum(EventLightningAward.extra_credit))
              .join(EventLightningAward, EventLightningAward.completion_id == Row.id)
              .filter(EventLightningAward.event_id == event_id,
                      EventLightningAward.extra_credit > 0, *credited)
              .group_by(Row.id, Row.task_id, Row.player_id).all())

    rows = []
    if single:
        by_player: dict = {}
        for _cid, task_id, pid, extra in extras:
            by_player[(task_id, pid)] = by_player.get((task_id, pid), 0) + int(extra or 0)
        rows += [
            {"player_id": pid, "team_id": team_id, "task_id": task_id,
             "skill": skills[(task_id, None)], "quantity": quantity,
             "extra": by_player.get((task_id, pid), 0), "guid": None, "at": at}
            for task_id, pid, team_id, quantity, at in
            session.query(Row.task_id, Row.player_id, func.max(Row.team_id),
                          func.sum(Row.quantity), func.max(Row.created_at))
            .filter(Row.task_id.in_(single), *credited)
            .group_by(Row.task_id, Row.player_id).all()
        ]
    if shared:
        by_row = {cid: int(extra or 0) for cid, _task, _pid, extra in extras}
        rows += [
            {"player_id": pid, "team_id": team_id, "task_id": task_id,
             "skill": (skills.get((task_id, None))
                       or skills.get((task_id, str(label or "").strip().lower()))),
             "quantity": quantity, "extra": by_row.get(cid, 0), "guid": guid, "at": at}
            for cid, task_id, pid, team_id, label, quantity, guid, at in
            session.query(Row.id, Row.task_id, Row.player_id, Row.team_id,
                          Row.matched_target, Row.quantity, Row.submission_guid,
                          Row.created_at)
            .filter(Row.task_id.in_(shared), *credited).all()
        ]
    return rows


def skill_rows_by_player(session, event_id: int, player_ids: Iterable[int]) -> Dict[int, list]:
    """``{player_id: [{"skill", "xp", "hours", "last_at", "frozen"}]}``, the
    ``skill_rows`` of ``services.event_effort.rows_to_summary``. Empty for an
    event whose skilling tasks earn no effort. Raises on a database error:
    a caller that pays points must not mistake one for zero hours."""
    from db.models import Event, EventProgress, EventTask
    from services.event_effort import fold_xp_rows, skill_effort_applies
    from utils.event_window import effective_window_start

    pids = sorted({int(p) for p in player_ids if p is not None})
    if not pids:
        return {}
    event = (session.query(Event.kind, Event.starts_at, Event.activated_at)
             .filter(Event.id == event_id).first())
    if event is None or not skill_effort_applies(event.kind, event.activated_at):
        return {}
    skills = _task_skills(
        session.query(EventTask.id, EventTask.type, EventTask.target, EventTask.config)
        .filter(EventTask.event_id == event_id,
                EventTask.type.in_(("xp_target", "loot_sweep"))).all())
    if not skills:
        return {}
    task_ids = sorted({task_id for task_id, _label in skills})
    feeds: dict = {}
    for (task_id, _label), skill in skills.items():
        feeds.setdefault(skill, set()).add(task_id)

    folded = fold_xp_rows(_ledger_rows(session, event_id, pids, skills, feeds))
    if not folded:
        return {}

    done = {(int(task_id), team_id) for task_id, team_id in
            session.query(EventProgress.task_id, EventProgress.team_id)
            .filter(EventProgress.task_id.in_(task_ids),
                    EventProgress.completed.is_(True)).all()}
    start = effective_window_start(event.starts_at, event.activated_at)
    readings = _starting_stats(session, event_id, list(folded), start)
    out: Dict[int, list] = {}
    for pid, by_skill in folded.items():
        hours = price_xp({skill: e["xp"] for skill, e in by_skill.items()}, readings.get(pid))
        out[pid] = [
            {"skill": skill, "xp": e["xp"], "hours": hours[skill], "last_at": e["last_at"],
             "frozen": all((task_id, e["team_id"]) in done for task_id in feeds[skill])}
            for skill, e in by_skill.items()
        ]
    return out


def skill_rows_for_display(session, event_id: int, player_ids: Iterable[int]) -> Dict[int, list]:
    """:func:`skill_rows_by_player` for display: a failure shows the kills alone."""
    try:
        return skill_rows_by_player(session, event_id, player_ids)
    except Exception:
        log.exception("skilling effort unavailable for event %s", event_id)
        return {}
