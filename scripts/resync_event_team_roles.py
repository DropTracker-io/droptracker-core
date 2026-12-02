"""Re-check every rostered player's event team role on draft/active events.

Until 2026-12-02 the core bot recorded a rostered player who was NOT in the
clan's Discord server (Discord answers 404) as handled in
``web_event_team_discord.member_state``, and never looked again. A player who
joined the server later never got their team role. The database cannot tell
those players apart from ones who really got it, so this script forgets the
"already applied" mark for everyone still on the roster and flags the row
``members_dirty``. On its next tick the bot re-sends the role to each of them:
the PUT is a no-op for people who already have it, and anyone still absent
lands on the new absentee list and is retried on a backoff.

Ids in ``member_state`` that are no longer on the roster are kept, so pending
role removals still happen. Rows of ``past`` events are skipped. The roles go
out at the bot's normal pace (25 member calls per row per tick).

Run with the core bot up, after deploying the absentee fix:

    venv/bin/python -m scripts.resync_event_team_roles                # dry run
    venv/bin/python -m scripts.resync_event_team_roles --event 196    # one event
    venv/bin/python -m scripts.resync_event_team_roles --apply
"""
from __future__ import annotations

import argparse
import json

from db.models import Event, EventTeam, EventTeamDiscord, Session
from services.event_team_discord_bot import _desired_member_ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=int, help="only this event id")
    parser.add_argument("--apply", action="store_true",
                        help="write the changes (default: dry run)")
    args = parser.parse_args()

    session = Session()
    try:
        query = (session.query(EventTeamDiscord, EventTeam, Event)
                 .join(EventTeam, EventTeam.id == EventTeamDiscord.team_id)
                 .join(Event, Event.id == EventTeamDiscord.event_id)
                 .filter(EventTeamDiscord.role_id.isnot(None),
                         EventTeamDiscord.sync_status.in_(("synced", "pending")),
                         Event.status.in_(("draft", "active"))))
        if args.event is not None:
            query = query.filter(Event.id == args.event)
        rows = query.order_by(EventTeamDiscord.id.asc()).all()
        total = 0
        for row, team, event in rows:
            try:
                state = set(json.loads(row.member_state)) if row.member_state else set()
            except (ValueError, TypeError):
                state = set()
            desired = _desired_member_ids(session, team.id)
            recheck = state & desired
            missing = desired - state
            total += len(recheck) + len(missing)
            print(f"event {event.id} ({event.name!r}) team {team.id} ({team.name!r}): "
                  f"re-check {len(recheck)}, never applied {len(missing)}, "
                  f"pending removal {len(state - desired)}")
            row.member_state = json.dumps(sorted(state - desired))
            row.members_dirty = True
        print(f"{len(rows)} row(s), {total} role call(s) queued")
        if args.apply:
            session.commit()
            print("applied")
        else:
            session.rollback()
            print("dry run (pass --apply to write)")
    finally:
        session.close()


if __name__ == "__main__":
    main()
