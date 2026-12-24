"""Restore bingo tile marks that a mid-event board save wiped (bug #296).

Saving a live board recreated its cells without re-marking the tiles teams had
already completed, so they showed as unfinished on the site and in Discord.
The save itself is fixed; this repairs events hit before that. Marks are
rebuilt from ``EventProgress.completed``. Progress and task points are never
touched, and nothing is announced.

An event is refused when the restored marks would complete a line or blackout
bonus the team has not been paid: its scores need re-deriving too, which posts
to Discord and deserves its own look.

Usage:
    venv/bin/python -m scripts.repair_bingo_cell_marks --event 205 --event 281
    venv/bin/python -m scripts.repair_bingo_cell_marks --event 205 --apply
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.models import (  # noqa: E402
    AuditLog, Event, EventBingoCell, EventCompletion, EventProgress, EventTeam,
    session,
)
from services import event_engine  # noqa: E402

APPLIED = ("auto", "confirmed", "manual")


def _finishers(s, event_id: int) -> dict:
    """(task_id, team_id) -> player of the last applied row up to completion."""
    done = {
        (p.task_id, p.team_id): p.completed_at
        for p in s.query(EventProgress).filter(
            EventProgress.event_id == event_id,
            EventProgress.completed.is_(True)).all()
    }
    out = {}
    for row in s.query(EventCompletion).filter(
            EventCompletion.event_id == event_id,
            EventCompletion.status.in_(APPLIED)).order_by(EventCompletion.id).all():
        key = (row.task_id, row.team_id)
        if key not in done or row.source_type == "bonus" or row.player_id is None:
            continue
        if done[key] is None or row.created_at <= done[key]:
            out[key] = row.player_id
    return out


def _unpaid_bonuses(s, ev, cells: list, team_ids: set) -> dict:
    """team_id -> bonus notes the board now earns with no applied ledger row."""
    out = {}
    for team_id in sorted(team_ids):
        done = event_engine._team_completed_idxs(s, cells, team_id)
        earned = set()
        if ev.bonus_line_points:
            size = event_engine._board_size_for({"board_size": ev.board_size}, cells)
            earned |= {f"line:{key}" for key in event_engine.completed_lines(size, done)}
        if ev.bonus_blackout_points and len(done) == len(cells):
            earned.add(event_engine.BLACKOUT_NOTE)
        paid = {row.note for row in s.query(EventCompletion).filter(
            EventCompletion.event_id == ev.id, EventCompletion.team_id == team_id,
            EventCompletion.source_type == "bonus",
            EventCompletion.status.in_(event_engine.APPLIED_BONUS_STATUSES)).all()}
        if earned - paid:
            out[team_id] = sorted(earned - paid)
    return out


def repair(s, event_id: int, apply: bool) -> int:
    ev = s.query(Event).filter(Event.id == event_id).first()
    if ev is None or not ev.has_bingo:
        print(f"event {event_id}: not found or not a bingo event, skipped")
        return 0
    marks = event_engine.restore_completed_cells(s, ev, _finishers(s, event_id))
    cells = {c.id: c for c in s.query(EventBingoCell).filter(
        EventBingoCell.event_id == event_id).all()}
    teams = {t.id: t.name for t in s.query(EventTeam).filter(
        EventTeam.event_id == event_id).all()}
    unpaid = _unpaid_bonuses(s, ev, list(cells.values()), {t for _, t in marks})
    if unpaid:
        s.rollback()
        print(f"event {event_id}: skipped, marks would complete unpaid bonuses {unpaid}")
        return 0
    print(f"event {event_id} {ev.name!r} ({ev.status}): {len(marks)} mark(s) to restore")
    for cell_id, team_id in marks:
        cell = cells[cell_id]
        print(f"  tile {cell.idx:>2}  {teams.get(team_id)}: {cell.label}")
    if marks and apply:
        s.add(AuditLog(
            actor_user_id=None, group_id=ev.group_id, event_id=event_id,
            action="event.bingo.repair", target=f"web_events.{event_id}.bingo",
            before=None, after=f"restored {len(marks)} tile mark(s), bug #296"))
        s.commit()
    else:
        s.rollback()
    return len(marks)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event", type=int, action="append", required=True)
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = parser.parse_args()
    try:
        total = sum(repair(session, eid, args.apply) for eid in args.event)
    finally:
        session.rollback()
        session.close()
    print(f"{'Restored' if args.apply else 'DRY RUN, would restore'} {total} mark(s)")


if __name__ == "__main__":
    main()
