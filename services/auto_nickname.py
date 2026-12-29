"""Set a member's server nickname to their claimed RSN.

Opt-in per group (``auto_set_member_nicknames``, off by default). A group
picks the format with ``member_nickname_format``: the claimed RSN alone, or
the member's main account and their alts in that clan, "Main | Alt" (suggestion
#305). Three jobs:

* **After a claim.** Every successful claim (``/claim-rsn``, the website, the
  Activity, plugin registration: all go through ``db.player_claims``) queues
  a ``rsn_nickname`` outbox row. The core bot then walks every opted-in
  group's Discord server the claimer is a member of and renames them to the
  claimed RSN. Being in the server is what counts, so a member whose account
  is not on the clan's WOM roster yet is still renamed.
* **When a group turns it on.** Flipping the setting off->on (website PATCH or
  the Discord settings panel) queues a ``nickname_backfill`` row, and the bot
  renames everyone in the group who has already claimed an account. Members
  with several accounts in the group keep their nickname when it already is
  one of them; otherwise they get the oldest-tracked one, usually the main.

* **When a member's accounts change** (``nickname_refresh``): a new main, an
  account hidden, unclaimed or renamed, an alt joining or leaving the clan.
  Only for groups on the main-and-alts format; :func:`request_refresh`.

Main-and-alts names never include a hidden account (``/hideme``), so they
can't reveal one, and leave out whole names that don't fit Discord's 32
characters. A server whose nicknames GuildTracker manages is left to it.

The backfill works from the group's own membership, not the server's member
list: the core app does not hold the privileged Server Members intent (it is
in 400+ servers), so it cannot list members, only look one up. Someone in the
server whose claimed account is not in the group is not found by the
backfill; their next ``/claim-rsn`` renames them.

Why the outbox and not a direct call: ``web_api`` never opens a Discord
connection, and one queue keeps every surface identical. The drain only
*starts* each job (:func:`handle_outbox_row`) and moves on; renames run as
background tasks, since a backfill can take minutes of rate-limited calls and
must not hold up the other queued messages. A bot restart mid-backfill drops
the rest of it; re-saving the setting off then on runs it again.

Best effort by contract: Discord refuses to rename the server owner, or anyone
whose highest role sits at or above the bot's, and the bot may lack Manage
Nicknames. Each rename fails on its own and is logged.
"""
from __future__ import annotations

import asyncio
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from db.app_logger import AppLogger
from utils import group_config as gc

app_logger = AppLogger()

# Discord's nickname limit. One OSRS name is at most 12 characters, so two
# always fit ("Main | Alt"); a third may not.
MAX_NICKNAME_LENGTH = 32
NAME_SEPARATOR = " | "

FORMAT_RSN = "rsn"
FORMAT_MAIN_ALTS = "main_alts"

SETTING_KEYS = (gc.AUTO_SET_MEMBER_NICKNAMES, gc.MEMBER_NICKNAME_FORMAT)

# The global group every unaffiliated player lands in; never a clan server.
GLOBAL_GROUP_ID = 2

# Outbox kinds this module owns (discord_outbox.drain_once hands them here).
KIND_CLAIM = "rsn_nickname"        # channel_id = Discord user id, content = RSN
KIND_BACKFILL = "nickname_backfill"  # channel_id = guild id, ref_id = group id
KIND_REFRESH = "nickname_refresh"  # channel_id = Discord user id
OUTBOX_KINDS = (KIND_CLAIM, KIND_BACKFILL, KIND_REFRESH)

# Pause between members during a backfill. interactions already honours
# Discord's rate limits; this keeps one big clan from hogging the bucket.
BACKFILL_PAUSE_SECONDS = 0.25

REASON = "DropTracker: set to claimed RSN"

# Strong references to in-flight tasks: the event loop only holds weak ones,
# so an unreferenced task can be collected before it finishes.
_pending: set = set()
# Guilds with a backfill running, so a double toggle doesn't run two at once.
_backfilling: set = set()


def nickname_for(rsn: Optional[str]) -> Optional[str]:
    """The nickname to apply for ``rsn``, or ``None`` when there is nothing
    sensible to set."""
    name = (rsn or "").strip()
    if not name:
        return None
    return name[:MAX_NICKNAME_LENGTH]


def join_names(names: Iterable[Optional[str]]) -> Optional[str]:
    """"Main | Alt | Alt" from names in display order. A name that would pass
    Discord's limit is left out whole, never cut short; a later, shorter one
    may still fit."""
    out = ""
    seen = set()
    for raw in names:
        name = nickname_for(raw)
        if not name or name.lower() in seen:
            continue
        joined = f"{out}{NAME_SEPARATOR}{name}" if out else name
        if len(joined) > MAX_NICKNAME_LENGTH:
            continue
        seen.add(name.lower())
        out = joined
    return out or None


def _parse_guild_id(raw) -> Optional[int]:
    try:
        gid = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return gid if gid > 0 else None


# --------------------------------------------------------------------------- #
# Enqueue side (any process; caller supplies the session)
# --------------------------------------------------------------------------- #
def turned_on(before, after) -> bool:
    """True only for an off->on flip. ``before`` is the stored string, or
    None when there was no row (which reads as the default: off)."""
    return gc.is_truthy(after) and not gc.is_truthy(before)


def enqueue_claim_rename(session, discord_id, rsn, *, commit: bool = True) -> bool:
    """Queue the after-claim rename. The bot decides which servers apply."""
    nickname = nickname_for(rsn)
    if not nickname or not discord_id:
        return False
    from services import discord_outbox

    discord_outbox.enqueue(session, channel_id=str(discord_id), content=nickname,
                           kind=KIND_CLAIM, ref_type="player_claim", commit=commit)
    return True


def needs_backfill(before: Tuple, after: Tuple) -> bool:
    """``(switch, format)`` before and after a save: members are renamed when
    the setting goes on, or when its format changes while it is on."""
    if turned_on(before[0], after[0]):
        return True
    return gc.is_truthy(after[0]) and _format(before[1]) != _format(after[1])


def _format(value) -> str:
    return FORMAT_MAIN_ALTS if str(value or "").strip() == FORMAT_MAIN_ALTS else FORMAT_RSN


def read_settings(session, group_id: int) -> Tuple[Optional[str], Optional[str]]:
    """The group's stored ``(switch, format)``. The lowest id wins, as for
    every other reader (rows can be duplicated)."""
    from db.models import GroupConfiguration

    rows = (
        session.query(GroupConfiguration.config_key, GroupConfiguration.config_value)
        .filter(GroupConfiguration.group_id == group_id,
                GroupConfiguration.config_key.in_(SETTING_KEYS))
        .order_by(GroupConfiguration.id.desc())
        .all()
    )
    stored = {key: value for key, value in rows}
    return (stored.get(gc.AUTO_SET_MEMBER_NICKNAMES), stored.get(gc.MEMBER_NICKNAME_FORMAT))


def enqueue_backfill_if_changed(session, group_id: int, before: Tuple, after: Tuple, *,
                                actor_user_id=None) -> bool:
    """Queue a backfill when a save changes what members should be called.
    ``before``/``after`` are ``(switch, format)`` stored values. Does not
    commit: call it inside the transaction that saves the settings, so the
    job exists exactly when the change does."""
    if not needs_backfill(before, after) or int(group_id) == GLOBAL_GROUP_ID:
        return False
    from db.models import Group
    from services import discord_outbox

    row = session.query(Group.guild_id).filter(Group.group_id == group_id).first()
    guild_id = _parse_guild_id(row[0]) if row else None
    if guild_id is None:
        return False
    discord_outbox.enqueue(session, channel_id=str(guild_id), kind=KIND_BACKFILL,
                           ref_type="group", ref_id=int(group_id),
                           actor_user_id=actor_user_id, commit=False)
    return True


def request_refresh(session, user_id, *, commit: bool = True) -> bool:
    """A member's accounts changed: bring their nickname up to date in the
    clans that show main and alts. Queues nothing when no clan does. Best
    effort: never raises, since the change itself matters more."""
    if user_id is None:
        return False
    try:
        from db.models import GroupConfiguration, User
        from services import discord_outbox

        used = (
            session.query(GroupConfiguration.id)
            .filter(GroupConfiguration.config_key == gc.MEMBER_NICKNAME_FORMAT,
                    GroupConfiguration.config_value == FORMAT_MAIN_ALTS)
            .first()
        )
        if used is None:
            return False
        row = session.query(User.discord_id).filter(User.user_id == user_id).first()
        if row is None or not row[0]:
            return False
        discord_outbox.enqueue(session, channel_id=str(row[0]), kind=KIND_REFRESH,
                               ref_type="player_claim", commit=commit)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[auto_nickname] couldn't queue a refresh for user {user_id}: {e}")
        return False


# --------------------------------------------------------------------------- #
# Pure planning
# --------------------------------------------------------------------------- #
def select_target_guilds(rows) -> List[Tuple[int, int]]:
    """``(group_id, guild_id, config_value)`` rows → the servers to visit.
    Truthiness is ``gc.is_truthy``, not SQL, so every stored form ("true",
    "1", " True ") reads the way it does everywhere else. One guild is
    returned once even if two groups share it."""
    targets: List[Tuple[int, int]] = []
    seen = set()
    for group_id, guild_id, value in rows:
        if not gc.is_truthy(value):
            continue
        gid = _parse_guild_id(guild_id)
        if gid is None or gid in seen:
            continue
        seen.add(gid)
        targets.append((group_id, gid))
    return targets


def plan_backfill(rows: Iterable[Tuple[object, object]]) -> List[Tuple[int, List[str]]]:
    """``(discord_id, player_name)`` rows, oldest player first → one entry
    per Discord user with every usable name they hold in the group, in that
    order. The first name is the one a rename uses."""
    names: Dict[int, List[str]] = {}
    for discord_id, player_name in rows:
        try:
            uid = int(str(discord_id).strip())
        except (TypeError, ValueError):
            continue
        nickname = nickname_for(player_name)
        if not nickname:
            continue
        bucket = names.setdefault(uid, [])
        if nickname not in bucket:
            bucket.append(nickname)
    return list(names.items())


# --------------------------------------------------------------------------- #
# DB reads (worker thread, own session — the services/news_optin shape)
# --------------------------------------------------------------------------- #
def _load_target_guilds() -> List[Tuple[int, int]]:
    """``(group_id, guild_id)`` for every group with the option on."""
    from db.models import Group, GroupConfiguration
    from db.models.base import Session

    session = Session()
    try:
        rows = (
            session.query(Group.group_id, Group.guild_id, GroupConfiguration.config_value)
            .join(GroupConfiguration, GroupConfiguration.group_id == Group.group_id)
            .filter(GroupConfiguration.config_key == gc.AUTO_SET_MEMBER_NICKNAMES)
            .filter(Group.group_id != GLOBAL_GROUP_ID)
            .all()
        )
    finally:
        session.rollback()
        session.close()
    return select_target_guilds(rows)


def _clan_names(session, user_ids, group_id: int) -> Dict[int, Optional[str]]:
    """user_id -> "Main | Alt" for one clan, None when every account they
    have in it is hidden. Users with no account in the clan are absent."""
    from db.main_accounts import compute
    from db.models import Player

    mains = compute(session, user_ids, [group_id])
    ids = {pid for main, alts, _accs in mains.values() for pid in (main, *alts) if pid is not None}
    names = dict(session.query(Player.player_id, Player.player_name)
                 .filter(Player.player_id.in_(ids)).all()) if ids else {}
    return {uid: join_names(names.get(pid) for pid in (main, *alts))
            for (uid, _gid), (main, alts, _accs) in mains.items()}


def _guildtracker_names(session, guild_id) -> bool:
    """Whether GuildTracker sets the nicknames in this server."""
    from db.models.guildtracker import GuildTrackerLink

    return session.query(GuildTrackerLink.group_id).filter(
        GuildTrackerLink.guild_id == str(guild_id),
        GuildTrackerLink.connected.is_(True),
        GuildTrackerLink.names_source.is_(True),
        GuildTrackerLink.names_off_at.is_(None)).first() is not None


def _load_member_names(discord_id, targets: Sequence[Tuple[int, int]],
                       rsn: Optional[str] = None) -> Dict[int, Optional[str]]:
    """group_id -> this member's nickname, for the ``targets`` that use the
    main-and-alts format (the others are absent). None means leave them as
    they are. ``rsn`` is a name they just claimed: it is used alone where the
    clan's roster has none of their accounts yet, unless it is hidden."""
    from db.models import GroupConfiguration, Player, User
    from db.models.base import Session

    group_ids = [gid for gid, _guild in targets]
    if not group_ids:
        return {}
    session = Session()
    try:
        formats = dict(
            session.query(GroupConfiguration.group_id, GroupConfiguration.config_value)
            .filter(GroupConfiguration.config_key == gc.MEMBER_NICKNAME_FORMAT,
                    GroupConfiguration.group_id.in_(group_ids))
            .order_by(GroupConfiguration.id.desc())
            .all()
        )
        combined = [(g, guild) for g, guild in targets if _format(formats.get(g)) == FORMAT_MAIN_ALTS]
        if not combined:
            return {}
        user = session.query(User.user_id, User.hidden).filter(User.discord_id == str(discord_id)).first()
        if user is None:
            return {g: None for g, _guild in combined}
        alone = None
        if rsn and not user[1]:
            claimed = (session.query(Player.hidden)
                       .filter(Player.user_id == user[0], Player.player_name == rsn).first())
            alone = nickname_for(rsn) if claimed is not None and not claimed[0] else None
        out: Dict[int, Optional[str]] = {}
        for group_id, guild_id in combined:
            if _guildtracker_names(session, guild_id):
                out[group_id] = None
                continue
            names = _clan_names(session, [user[0]], group_id)
            out[group_id] = names[user[0]] if user[0] in names else alone
        return out
    finally:
        session.rollback()
        session.close()


def _load_backfill(group_id: int, guild_id: int) -> Optional[List[Tuple[int, List[str]]]]:
    """The group's claimed members, or None when the job is stale: the
    setting was switched off again, or the group moved server, before the
    bot got to it. Read straight from the table, not the 30s config cache,
    because the write happened in another process."""
    from db.models import Group, Player, User
    from db.models.associations import user_group_association as uga
    from db.models.base import Session

    session = Session()
    try:
        switch, name_format = read_settings(session, group_id)
        group = session.query(Group.guild_id).filter(Group.group_id == group_id).first()
        if not gc.is_truthy(switch):
            return None
        if not group or _parse_guild_id(group[0]) != int(guild_id):
            return None
        if _format(name_format) == FORMAT_MAIN_ALTS:
            if _guildtracker_names(session, guild_id):
                return None
            users = (
                session.query(User.user_id, User.discord_id)
                .join(Player, Player.user_id == User.user_id)
                .join(uga, uga.c.player_id == Player.player_id)
                .filter(uga.c.group_id == group_id)
                .distinct().all()
            )
            names = _clan_names(session, [u for u, _d in users], group_id)
            return plan_backfill((discord_id, names.get(uid)) for uid, discord_id in users)
        rows = (
            session.query(User.discord_id, Player.player_name)
            .join(Player, Player.user_id == User.user_id)
            .join(uga, uga.c.player_id == Player.player_id)
            .filter(uga.c.group_id == group_id)
            .order_by(Player.player_id)
            .all()
        )
    finally:
        session.rollback()
        session.close()
    return plan_backfill(rows)


# --------------------------------------------------------------------------- #
# Discord side
# --------------------------------------------------------------------------- #
async def _rename_member(guild, discord_id: int, nickname: str,
                         keep: Sequence[str] = ()) -> str:
    """Rename one member of ``guild``. ``keep`` lists nicknames that already
    count as right. Returns ``renamed`` | ``unchanged`` | ``not_member`` |
    ``owner``; Discord errors propagate."""
    member = await guild.fetch_member(discord_id)
    if member is None:
        return "not_member"
    if guild.is_owner(discord_id):
        # Discord rejects every rename of the owner, whatever our permissions.
        return "owner"
    current = member.nick or ""
    if current == nickname or (current and current in keep):
        return "unchanged"
    await member.edit_nickname(nickname, reason=REASON)
    return "renamed"


async def _rename_in_guild(bot, guild_id: int, discord_id: int, nickname: str) -> str:
    """:func:`_rename_member` by guild id; ``no_guild`` when the bot is not
    in it any more."""
    guild = await bot.fetch_guild(guild_id)
    if guild is None:
        return "no_guild"
    return await _rename_member(guild, discord_id, nickname)


def _warn(message: str) -> None:
    app_logger.log(log_type="warning", data=f"auto nickname: {message}",
                   app_name="core", description="auto_nickname")


async def apply_rsn_nickname(bot, discord_id, rsn) -> dict:
    """Rename ``discord_id`` to ``rsn`` (or to their main and alts, where the
    group shows those) in every opted-in group's server they are in. Never
    raises; returns outcome counts."""
    counts: dict = {}
    nickname = nickname_for(rsn)
    if not nickname:
        return counts
    try:
        targets = await asyncio.to_thread(_load_target_guilds)
        member_names = await asyncio.to_thread(_load_member_names, discord_id, targets, nickname)
    except Exception as e:  # noqa: BLE001
        _warn(f"target lookup failed: {e}")
        return counts
    await _rename_everywhere(bot, discord_id, [
        (group_id, guild_id, member_names.get(group_id, nickname))
        for group_id, guild_id in targets], counts)
    return counts


async def refresh_nickname(bot, discord_id) -> dict:
    """Bring one member's nickname up to date in the servers of the clans
    that show main and alts. Never raises; returns outcome counts."""
    counts: dict = {}
    try:
        targets = await asyncio.to_thread(_load_target_guilds)
        member_names = await asyncio.to_thread(_load_member_names, discord_id, targets)
    except Exception as e:  # noqa: BLE001
        _warn(f"refresh lookup failed: {e}")
        return counts
    await _rename_everywhere(bot, discord_id, [
        (group_id, guild_id, member_names[group_id])
        for group_id, guild_id in targets if group_id in member_names], counts)
    return counts


async def _rename_everywhere(bot, discord_id, plan, counts: dict) -> None:
    """``plan``: ``(group_id, guild_id, nickname or None)``. One refused
    server never stops the others."""
    for group_id, guild_id, nickname in plan:
        if not nickname:
            continue
        try:
            outcome = await _rename_in_guild(bot, guild_id, int(discord_id), nickname)
        except Exception as e:  # noqa: BLE001 - Forbidden / hierarchy / HTTP
            outcome = "failed"
            _warn(f"couldn't rename {discord_id} to {nickname!r} in guild {guild_id} "
                  f"(group {group_id}): {e}")
        counts[outcome] = counts.get(outcome, 0) + 1


async def backfill_group(bot, group_id: int, guild_id: int) -> dict:
    """Rename every claimed member of ``group_id`` in ``guild_id``. Never
    raises; returns outcome counts (``skipped`` when the job was stale or one
    is already running for this server)."""
    guild_id = int(guild_id)
    if guild_id in _backfilling:
        return {"skipped": 1}
    _backfilling.add(guild_id)
    counts: dict = {}
    try:
        try:
            plan = await asyncio.to_thread(_load_backfill, int(group_id), guild_id)
        except Exception as e:  # noqa: BLE001
            _warn(f"backfill lookup failed for group {group_id}: {e}")
            return counts
        if plan is None:
            return {"skipped": 1}
        try:
            guild = await bot.fetch_guild(guild_id)
        except Exception as e:  # noqa: BLE001
            _warn(f"backfill: guild {guild_id} unavailable: {e}")
            guild = None
        if guild is None:
            return {"no_guild": 1}

        for discord_id, names in plan:
            try:
                outcome = await _rename_member(guild, discord_id, names[0], keep=names)
            except Exception as e:  # noqa: BLE001
                counts["failed"] = counts.get("failed", 0) + 1
                if counts["failed"] <= 3:  # one bad permission fails them all
                    _warn(f"backfill: couldn't rename {discord_id} in guild {guild_id} "
                          f"(group {group_id}): {e}")
            else:
                counts[outcome] = counts.get(outcome, 0) + 1
            if BACKFILL_PAUSE_SECONDS:
                await asyncio.sleep(BACKFILL_PAUSE_SECONDS)

        app_logger.log(log_type="info",
                       data=f"auto nickname: backfill group {group_id} guild {guild_id}: {counts}",
                       app_name="core", description="auto_nickname")
        return counts
    finally:
        _backfilling.discard(guild_id)


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def handle_outbox_row(bot, row) -> None:
    """Start the job an outbox row describes and return at once (see the
    module docstring for why the drain must not wait on it)."""
    if row.kind == KIND_CLAIM:
        _spawn(apply_rsn_nickname(bot, row.channel_id, row.content))
    elif row.kind == KIND_REFRESH:
        _spawn(refresh_nickname(bot, row.channel_id))
    elif row.kind == KIND_BACKFILL:
        if not row.ref_id:
            raise ValueError("nickname_backfill row without a group id")
        _spawn(backfill_group(bot, int(row.ref_id), int(row.channel_id)))
    else:
        raise ValueError(f"not an auto-nickname kind: {row.kind}")
