"""Who an in-game announcement goes to, inside the group that sends it.

An announcement goes to every member of its group. These optional filters
narrow that, and a member has to pass every one that is set:

    {"leaders": "owner" | "leaders",       group owners / owners and admins
     "version_below": "6.1.56",            last seen on an older plugin
     "version_at_least": "6.1.50",         last seen on this plugin or newer
     "discord": "linked" | "not_linked",   account claimed by a Discord user
     "clan": "in_clan" | "no_clan"}        global group only: in any clan

For a clan, "leaders" are that clan's own. The global group holds every
player, so there it means the leaders of any clan.

A leader is a person, so every account they have claimed that is in the group
gets the message. Discord server managers without a DropTracker role can't be
listed ahead of time and are not included.

Plugin versions come from ``player_plugin_versions`` (written per submission
since 2026-10-04). A player with no sighting has no known version and matches
neither version filter: a message meant for old versions must not land on
people we know nothing about.

Any failure here raises. A filter that can't be applied must never turn into
a message to everyone.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from utils.plugin_versions import version_tuple

GLOBAL_GROUP_ID = 2

LEADER_CHOICES = ("owner", "leaders")
DISCORD_CHOICES = ("linked", "not_linked")
CLAN_CHOICES = ("in_clan", "no_clan")
VERSION_KEYS = ("version_below", "version_at_least")
AUDIENCE_KEYS = ("leaders", "discord", "clan") + VERSION_KEYS


class AudienceError(ValueError):
    """An audience the sender has to fix; the message is shown to them."""


def normalize_audience(raw: Any, *, global_group: bool = False) -> dict:
    """The filters that are actually set, validated. ``{}`` = every member."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AudienceError("in_game_audience must be an object.")
    unknown = set(raw) - set(AUDIENCE_KEYS)
    if unknown:
        # Ignoring a filter we don't know would message more people than asked.
        raise AudienceError(f"Unknown audience filter '{sorted(map(str, unknown))[0]}'.")
    out: dict = {}
    for key, choices in (("leaders", LEADER_CHOICES), ("discord", DISCORD_CHOICES),
                         ("clan", CLAN_CHOICES)):
        value = raw.get(key)
        if value in (None, ""):
            continue
        if value not in choices:
            raise AudienceError(f"'{key}' must be one of {', '.join(choices)}.")
        out[key] = value
    if "clan" in out and not global_group:
        raise AudienceError("The clan filter only applies to the global group.")
    for key in VERSION_KEYS:
        value = raw.get(key)
        if value is None or not str(value).strip():
            continue
        parsed = version_tuple(str(value))
        if parsed is None:
            raise AudienceError("Plugin versions look like 6.1.56.")
        out[key] = ".".join(str(n) for n in parsed)
    low, high = out.get("version_at_least"), out.get("version_below")
    if low and high and version_tuple(low) >= version_tuple(high):
        raise AudienceError("No version is both that new and that old. Check the two versions.")
    return out


def latest_versions(rows: Iterable) -> dict:
    """``{player_id: (major, minor, patch)}``: the version each player was
    seen on last, from ``(player_id, version, last_seen)`` rows. A tie goes to
    the newer version. Unreadable versions are skipped."""
    best: dict = {}
    for player_id, version, last_seen in rows:
        parsed = version_tuple(version)
        if parsed is None or last_seen is None:
            continue
        candidate = (last_seen, parsed)
        if player_id not in best or candidate > best[player_id]:
            best[player_id] = candidate
    return {int(pid): parsed for pid, (_seen, parsed) in best.items()}


def version_matches(version: Optional[tuple], audience: dict) -> bool:
    if version is None:
        return False
    below = audience.get("version_below")
    if below and version >= version_tuple(below):
        return False
    at_least = audience.get("version_at_least")
    if at_least and version < version_tuple(at_least):
        return False
    return True


def _ids(rows) -> set:
    return {int(r[0]) for r in rows if r[0] is not None}


def _leader_player_ids(session, group_id: int, choice: str) -> set:
    from sqlalchemy import text

    sql = ("SELECT p.player_id FROM players p "
           "JOIN group_admins ga ON ga.user_id = p.user_id WHERE ")
    sql += "ga.group_id <> :gid" if int(group_id) == GLOBAL_GROUP_ID else "ga.group_id = :gid"
    if choice == "owner":
        sql += " AND ga.role = 'owner'"
    return _ids(session.execute(text(sql), {"gid": int(group_id)}).fetchall())


def _linked_player_ids(session, group_id: int) -> set:
    from sqlalchemy import text

    # IS NOT NULL, not truthiness: user_id 0 is a real person.
    return _ids(session.execute(text(
        "SELECT p.player_id FROM players p "
        "JOIN user_group_association uga ON uga.player_id = p.player_id "
        "WHERE uga.group_id = :gid AND p.user_id IS NOT NULL"),
        {"gid": int(group_id)}).fetchall())


def _clan_player_ids(session) -> set:
    from sqlalchemy import text

    return _ids(session.execute(text(
        "SELECT DISTINCT player_id FROM user_group_association "
        "WHERE player_id IS NOT NULL AND group_id <> :gid"),
        {"gid": GLOBAL_GROUP_ID}).fetchall())


def _version_rows(session, group_id: int):
    from sqlalchemy import text

    return session.execute(text(
        "SELECT v.player_id, v.version, v.last_seen FROM player_plugin_versions v "
        "JOIN user_group_association uga ON uga.player_id = v.player_id "
        "WHERE uga.group_id = :gid"),
        {"gid": int(group_id)}).fetchall()


def filter_members(session, group_id: int, members: set, audience: Optional[dict]) -> tuple[set, int]:
    """``(members who pass every filter, how many were left out only because
    their plugin version is unknown)``."""
    audience = audience or {}
    out = set(members)
    if audience.get("leaders"):
        out &= _leader_player_ids(session, group_id, audience["leaders"])
    if audience.get("discord"):
        linked = _linked_player_ids(session, group_id)
        out = out & linked if audience["discord"] == "linked" else out - linked
    if audience.get("clan"):
        in_clan = _clan_player_ids(session)
        out = out & in_clan if audience["clan"] == "in_clan" else out - in_clan
    unknown = 0
    if any(audience.get(k) for k in VERSION_KEYS):
        versions = latest_versions(_version_rows(session, group_id))
        unknown = sum(1 for pid in out if pid not in versions)
        out = {pid for pid in out if version_matches(versions.get(pid), audience)}
    return out, unknown
