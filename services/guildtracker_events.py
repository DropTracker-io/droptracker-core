"""Read GuildTracker's event log (dev-tracker #47 t503).

One ordered log covers every server that connected DropTracker
(``GET /events?after=<cursor>``). :func:`read_pass` reads pages from the saved
cursor, dispatches each event by type, and saves the new cursor **in the same
transaction** as everything the events wrote, so a crash replays the batch and
never skips one. Handlers are idempotent anyway (voice: GuildTracker's piece
id, see services/voice_points.py).

* Events for clans whose link is off (not connected, or the
  ``guildtracker_link`` flag is off) are skipped; the cursor still advances.
* ``ign.nickname_failed`` is recorded for the names clan's settings card.
* ``ign.updated`` / ``ign.cleared`` set by a member or staff never touch
  claims (D5); only "this member's name is not a claimed account" is recorded.
  Our own pushes come back as ``source: app`` and are ignored.
* One bad event is logged and skipped (savepoint), not allowed to wedge the log.
* GuildTracker keeps events 30 days. If the last good poll is older than that,
  a warning says events may have been missed; the reader resumes from what is
  left and the nightly name reconcile repairs names.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

log = logging.getLogger("guildtracker.events")

CURSOR_KEY = "events_cursor"
POLLED_KEY = "events_polled_at"
MAX_PAGES_PER_PASS = 20
RETENTION = timedelta(days=30)


def get_state(session, key: str, default: str = "") -> str:
    from db.models.guildtracker import GuildTrackerState

    row = session.get(GuildTrackerState, key)
    return row.value if row is not None and row.value is not None else default


def set_state(session, key: str, value: str) -> None:
    from db.models.guildtracker import GuildTrackerState

    row = session.get(GuildTrackerState, key)
    if row is None:
        session.add(GuildTrackerState(key=key, value=str(value)[:255]))
    else:
        row.value = str(value)[:255]


class _Links:
    """Active links per guild, loaded once per pass."""

    def __init__(self, session):
        self.session = session
        self.cache: dict = {}

    def for_guild(self, guild_id: str) -> list:
        if guild_id not in self.cache:
            from services.guildtracker_link import link_enabled, links_for_guild

            self.cache[guild_id] = [l for l in links_for_guild(self.session, guild_id)
                                    if link_enabled(l.group_id, session=self.session)]
        return self.cache[guild_id]


def _claimed(session, discord_id: str, name: str) -> bool:
    from services.guildtracker_names import claimed_names_by_discord

    return name.casefold() in claimed_names_by_discord(session, [discord_id]).get(discord_id, set())


def handle_event(session, event: dict, links: _Links, voice_ctx, stats: dict) -> None:
    from services import voice_points
    from services.guildtracker_names import clear_issues, record_issue

    etype = event.get("type")
    guild_id = str(event.get("guild_id") or "")
    data = event.get("data") or {}
    active = links.for_guild(guild_id) if guild_id else []
    if not active:
        stats["skipped"] += 1
        return
    if etype == "voice.session":
        voice_points.handle_piece(session, guild_id, data, voice_ctx, active)
        return
    names_clan = next((l for l in active if l.names_source), None)
    uid = str(data.get("user_id") or "")
    if names_clan is None or not uid:
        stats["skipped"] += 1
        return
    gid = names_clan.group_id
    if etype == "ign.nickname_failed":
        if data.get("reason") == "not_in_server":
            # Clan members who aren't on the Discord server are normal, not a
            # problem to list. GuildTracker names them if they join.
            clear_issues(session, gid, uid, ("nickname_failed",))
            return
        record_issue(session, gid, uid, "nickname_failed", str(data.get("reason") or "unknown"))
    elif etype == "ign.updated":
        if data.get("source") == "app":
            clear_issues(session, gid, uid, ("unclaimed_name",))
            return
        name = str(data.get("ign") or "")
        if name and not _claimed(session, uid, name):
            record_issue(session, gid, uid, "unclaimed_name", name)
        else:
            clear_issues(session, gid, uid, ("unclaimed_name",))
    elif etype == "ign.cleared":
        clear_issues(session, gid, uid, ("unclaimed_name", "nickname_failed"))
    else:
        stats["skipped"] += 1


def read_pass(session, client, now: Optional[datetime] = None, max_pages: int = MAX_PAGES_PER_PASS) -> dict:
    """Read and handle pages until caught up (or ``max_pages``). Commits per page."""
    from services import voice_points

    now = now or datetime.utcnow()
    stats = {"pages": 0, "events": 0, "skipped": 0, "errors": 0, "voice": {}}
    polled = get_state(session, POLLED_KEY)
    if polled:
        try:
            if now - datetime.fromisoformat(polled) > RETENTION:
                log.warning("guildtracker: last event poll was %s; events older than 30 days "
                            "are gone and may have been missed", polled)
        except ValueError:
            pass
    cursor = get_state(session, CURSOR_KEY, "0") or "0"
    voice_ctx = voice_points.BatchContext()
    for _ in range(max_pages):
        page = client.events(cursor)
        links = _Links(session)
        for event in page["data"]:
            stats["events"] += 1
            try:
                with session.begin_nested():
                    handle_event(session, event, links, voice_ctx, stats)
            except Exception as exc:  # one bad event must not wedge the log
                stats["errors"] += 1
                log.warning("guildtracker: event %s (%s) failed: %s", event.get("id"), event.get("type"), exc)
        cursor = page["next"] or cursor
        set_state(session, CURSOR_KEY, cursor)
        set_state(session, POLLED_KEY, now.isoformat(timespec="seconds"))
        session.commit()
        stats["pages"] += 1
        if not page["has_more"]:
            break
    stats["voice"] = dict(voice_ctx.stats)
    stats["cursor"] = cursor
    return stats
