"""Backfill event effort for kills that arrived with no kill count.

The game announces a kill count for bosses only. Since plugin 6.1.32 a drop
from anything else (rune dragons, demonic gorillas, tormented demons) carries
no ``kill_count``, and until the engine learned to count those kills from their
loot (suggestion #303) they earned no effort at all. The drops are all stored,
so the missing kills can be recounted.

A kill is one loot payload: the drops of one payload share the first part of
their ``unique_id`` (the client's send second). Counted per (player, NPC)
inside the player's window on the event (their join, or the event's start, up
to ``--until``, the event's end, or the moment every tile the NPC feeds was
done for their team), for NPCs in the event's effort map that Wise Old Man does
not price (a priced boss is made whole by its own counter).

``--until`` is when the live fix started counting (the droptracker-events
restart), so the two never count the same kill. What was added is remembered
per (event, player, NPC) in Redis, so a second run adds only the difference.

    python -m scripts.backfill_effort_uncounted_kills --until "2026-12-27 20:00:00"
    python -m scripts.backfill_effort_uncounted_kills --until "..." --event 281
    python -m scripts.backfill_effort_uncounted_kills --until "..." --apply
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

sys.path.insert(0, "/store/droptracker/disc")

from sqlalchemy import text  # noqa: E402

_MARKER_TTL = 90 * 86400


def _marker_key(event_id: int) -> str:
    return f"events:{event_id}:effbackfill"


def _freeze_at(entry: dict, done_at: dict):
    """When this NPC stopped counting for a team, or None if it still does."""
    tasks = [int(t) for t in (entry.get("tasks") or ()) if t is not None]
    if not tasks or any(t not in done_at for t in tasks):
        return None
    return max(done_at[t] for t in tasks)


def _kills(session, player_id: int, npc_ids, start, end) -> list:
    """``[(npc_id, first drop time of the kill)]`` for kills with no count."""
    ids = ",".join(str(int(i)) for i in npc_ids)
    rows = session.execute(text(f"""
        SET STATEMENT max_statement_time=20 FOR
        SELECT d.npc_id, MIN(d.date_added)
        FROM drops d
        WHERE d.player_id = :p AND d.date_added >= :s AND d.date_added < :e
          AND d.npc_id IN ({ids})
          AND (d.kill_count IS NULL OR d.kill_count = 0)
        GROUP BY d.npc_id,
                 COALESCE(SUBSTRING_INDEX(d.unique_id, '-', 1), d.date_added)
    """), {"p": player_id, "s": start, "e": end}).fetchall()
    return [(int(r[0]), r[1]) for r in rows]


def backfill(session, redis_conn, event_ids, until: datetime, apply: bool) -> tuple:
    from db.models import (Event, EventProgress, EventTask, EventTeam, NpcList)
    from services import event_engine as engine
    from services.event_effort import BOSS_BODYGUARDS

    query = session.query(Event)
    query = (query.filter(Event.id.in_(event_ids)) if event_ids
             else query.filter(Event.status == "active"))
    events = sorted(query.all(), key=lambda e: e.id)

    names_by_norm: dict = {}
    for npc_id, npc_name in session.query(NpcList.npc_id, NpcList.npc_name).all():
        names_by_norm.setdefault(engine._norm(npc_name), []).append(int(npc_id))

    total_rows = total_kills = 0
    for event in events:
        start = getattr(event, "activated_at", None) or event.starts_at
        if start is None:
            continue
        end = min(event.ends_at or until, until)
        tasks = [engine._task_to_dict(t) for t in
                 session.query(EventTask).filter(EventTask.event_id == event.id).all()
                 if t.type in engine.AUTO_TASK_TYPES]
        effort = engine.load_effort_npcs(session, redis_conn, event.id, tasks)
        # Only what nothing else counts: no Wise Old Man metric, not a clue
        # tier, and not a boss's bodyguard (never priced, so nothing to add).
        wanted = {norm: entry for norm, entry in effort.items()
                  if not entry.get("metric") and not norm.startswith("clue scroll")
                  and norm not in BOSS_BODYGUARDS and entry.get("npc_id")}
        if not wanted:
            continue
        norm_by_id = {nid: norm for norm in wanted for nid in names_by_norm.get(norm, ())}
        if not norm_by_id:
            continue

        teams = session.query(EventTeam).filter(EventTeam.event_id == event.id).all()
        participants = engine._load_participants(session, teams)
        done_at: dict = {}
        for team_id, task_id, completed_at in (
                session.query(EventProgress.team_id, EventProgress.task_id,
                              EventProgress.completed_at)
                .filter(EventProgress.event_id == event.id,
                        EventProgress.completed.is_(True)).all()):
            if team_id is not None:
                done_at.setdefault(int(team_id), {})[int(task_id)] = completed_at or start

        applied = {}
        try:
            applied = {(k.decode() if isinstance(k, bytes) else k): int(v)
                       for k, v in (redis_conn.hgetall(_marker_key(event.id)) or {}).items()}
        except Exception:
            pass

        header = False
        for player_id, memberships in sorted(participants.items()):
            for event_id, team_id, joined_at in memberships:
                if event_id != event.id:
                    continue
                p_start = max(start, joined_at) if joined_at else start
                if p_start >= end:
                    continue
                per_npc: dict = {}
                for npc_id, at in _kills(session, player_id, sorted(norm_by_id), p_start, end):
                    norm = norm_by_id[npc_id]
                    frozen = _freeze_at(wanted[norm], done_at.get(int(team_id), {}))
                    if frozen is not None and at >= frozen:
                        continue
                    count, last = per_npc.get(norm, (0, at))
                    per_npc[norm] = (count + 1, max(last, at))
                for norm, (found, last_at) in sorted(per_npc.items()):
                    entry = wanted[norm]
                    field = f"{player_id}:{entry['npc_id']}"
                    delta = found - applied.get(field, 0)
                    if delta <= 0:
                        continue
                    if not header:
                        print(f"\nevent {event.id} — {event.name} "
                              f"[{start:%Y-%m-%d %H:%M} .. {end:%Y-%m-%d %H:%M}]")
                        header = True
                    print(f"  player {player_id:>8} team {team_id:>5} "
                          f"{norm[:26]:<26} +{delta} kills")
                    total_rows += 1
                    total_kills += delta
                    if apply:
                        engine.record_effort(session, event.id, team_id, player_id,
                                             norm, entry, delta, source="plugin",
                                             at=last_at)
                        session.commit()
                        redis_conn.hset(_marker_key(event.id), field, found)
                        redis_conn.expire(_marker_key(event.id), _MARKER_TTL)
    return total_rows, total_kills


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--until", required=True,
                        help='count drops before this time, "YYYY-MM-DD HH:MM:SS" '
                             "(when the live fix went in)")
    parser.add_argument("--event", type=int, action="append",
                        help="limit to this event id (repeatable; default: active events)")
    parser.add_argument("--apply", action="store_true",
                        help="write the kills (default: dry run)")
    args = parser.parse_args()
    until = datetime.strptime(args.until, "%Y-%m-%d %H:%M:%S")

    from db import Session
    from utils.redis import redis_client

    with Session() as session:
        rows, kills = backfill(session, redis_client.client, args.event or [],
                               until, args.apply)
        session.rollback()
    verb = "added" if args.apply else "would add"
    print(f"\n{verb} {kills} kill(s) across {rows} (player, NPC) row(s)"
          f"{'' if args.apply or not rows else ' — re-run with --apply'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
